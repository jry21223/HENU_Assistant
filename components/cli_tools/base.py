from __future__ import annotations

import hashlib
from contextvars import ContextVar
import re
import json
from pathlib import Path
from typing import Any, Callable

from langbot_plugin.api.definition.components.tool.tool import Tool
from langbot_plugin.api.entities.builtin.provider import session as provider_session
from langbot_plugin.api.proxies.query_based_api import QueryBasedAPIProxy

from henu_plugin.storage_adapter import PluginStorageAdapter
from henu_plugin.yuketang_sync import sync_after_commit
from henu_plugin.service import (
    _await_cancellation_safe,
    _run_sync_cancellation_safe,
    SessionIdentity,
    get_current_user_paths,
    set_current_user_paths,
)
from henu_plugin.card_delivery import private_only_request


def _resolve_storage_key(session: provider_session.Session, identity_hint: dict[str, Any]) -> str:
    """Resolve storage only from the runtime-authenticated Session."""
    del identity_hint
    sender_id = str(session.sender_id or "").strip()
    launcher_id = str(session.launcher_id or "").strip()
    qq = sender_id or launcher_id or "unknown"

    storage_key = re.sub(r"[^0-9A-Za-z._-]+", "_", qq).strip("._-")
    if not storage_key:
        storage_key = hashlib.sha1(qq.encode("utf-8")).hexdigest()[:16]
    return storage_key


_LIBRARY_PLAN_RESULT = ContextVar("henu_library_plan_result", default=False)


class BaseHenuTool(Tool):
    tool_name = ""
    _TIME_PREFLIGHT_EXEMPT_TOOLS = {
        "system_status",
        "setup_account",
        "set_calibration_source",
    }

    async def call(
        self,
        params: dict[str, Any],
        session: provider_session.Session,
        query_id: int,
    ) -> dict[str, Any]:
        if not self.tool_name:
            return {"success": False, "msg": "tool_name 未设置"}

        delivery = getattr(self.plugin, "card_delivery", None)
        if delivery is not None:
            try:
                await delivery.clear(query_id)
            except Exception:
                pass

        scene = str(getattr(session.launcher_type, "value", session.launcher_type))
        if private_only_request(self.tool_name, params, scene):
            return {
                "success": False, "error_code": "private_only",
                "msg": "账号、课表、个人记录及预约操作请私聊机器人处理；群内未执行此次个人请求。",
                "reply_text": "账号、课表、个人记录及预约操作请私聊机器人处理。",
            }

        service = getattr(self.plugin, "service", None)
        if service is None:
            return {"success": False, "msg": "插件服务未初始化"}

        identity_hint = await self._load_identity_hint(query_id)

        # Resolve storage key and load user data from LangBot Storage
        storage_key = _resolve_storage_key(session, identity_hint)
        is_pure_request = getattr(service, "is_pure_request", None)
        if callable(is_pure_request) and is_pure_request(self.tool_name, params):
            result = await service.run_tool_async(
                self.tool_name,
                params,
                session,
                query_id,
                identity_hint,
            )
            if _LIBRARY_PLAN_RESULT.get():
                return result
            card_captured = await self._publish_delivery_result(result, session, query_id)
            self._prepare_delivery_result(result)
            await self._refresh_after_sensitive_success(query_id, params, result)
            self._strip_internal_fields(result)
            self._normalize_for_qq_delivery(result)
            if card_captured and isinstance(result, dict):
                result["_henu_card_captured"] = True
            return result

        storage_adapter = PluginStorageAdapter(self.plugin, storage_key)

        # Load user data from Storage to temp files
        user_paths = await storage_adapter.load_all()

        runtime_context = None
        result: dict[str, Any] | None = None
        storage_error: Exception | None = None
        execution_started = False
        try:
            # The transaction guard starts immediately after load_all acquires
            # the per-user lock, so preflight failures cannot leak staging.
            set_current_user_paths(user_paths)
            if self.should_preload_runtime_context(params):
                await self._prime_runtime_context_query_var(query_id)
                runtime_context = await self._ensure_runtime_context(
                    query_id,
                    session,
                    identity_hint,
                    service,
                )

            execution_started = True
            result = await service.run_tool_async(
                self.tool_name,
                params,
                session,
                query_id,
                identity_hint,
            )
        finally:
            try:
                if execution_started:
                    # Tool execution may make a late write before cancellation
                    # is propagated, so preserve the completed transaction.
                    try:
                        await _await_cancellation_safe(storage_adapter.save_all())
                    except Exception as exc:
                        storage_error = exc
                else:
                    await _await_cancellation_safe(storage_adapter.abort())
            finally:
                set_current_user_paths(None)

        if storage_error is not None:
            failure: dict[str, Any] = {
                "success": False,
                "msg": f"LangBot Storage 保存失败: {storage_error}",
            }
            if isinstance(result, dict):
                failure["tool_result"] = result
            return failure

        if isinstance(result, dict) and isinstance(runtime_context, dict):
            server_time = runtime_context.get("server_time")
            if isinstance(server_time, dict) and server_time:
                result.setdefault("server_time_snapshot", server_time)

        await sync_after_commit(self.plugin, storage_key, result)
        return await self._finish_delivery(result, params, session, query_id)

    async def _finish_delivery(self, result, params, session, query_id):
        if _LIBRARY_PLAN_RESULT.get():
            return result
        card_captured = await self._publish_delivery_result(result, session, query_id)
        self._prepare_delivery_result(result)
        await self._refresh_after_sensitive_success(query_id, params, result)
        self._strip_internal_fields(result)
        self._normalize_for_qq_delivery(result)
        if card_captured and isinstance(result, dict):
            result["_henu_card_captured"] = True
        return result

    def should_preload_runtime_context(self, params: dict[str, Any]) -> bool:
        return self.tool_name not in self._TIME_PREFLIGHT_EXEMPT_TOOLS

    def _prepare_delivery_result(self, result: Any) -> None:
        """Hook for tool-specific summaries before the generic size budget applies."""
        return

    async def _publish_delivery_result(self, result: Any, session: Any, query_id: int) -> bool:
        """Presentation hook before model payload compaction."""
        return False

    async def _load_identity_hint(self, query_id: int) -> dict[str, Any]:
        handler = getattr(self.plugin, "plugin_runtime_handler", None)
        if handler is None:
            return {}

        try:
            proxy = QueryBasedAPIProxy(query_id=query_id, plugin_runtime_handler=handler)
            query_vars = await proxy.get_query_vars()
        except Exception:
            return {}

        if not isinstance(query_vars, dict):
            return {}

        sender_id = query_vars.get("henu_sender_id") or query_vars.get("sender_id")
        launcher_id = query_vars.get("henu_launcher_id") or query_vars.get("launcher_id")
        launcher_type = query_vars.get("henu_launcher_type") or query_vars.get("launcher_type")

        result: dict[str, Any] = {}
        if sender_id not in (None, "", 0, "0"):
            result["sender_id"] = sender_id
        if launcher_id not in (None, "", 0, "0"):
            result["launcher_id"] = launcher_id
        if launcher_type not in (None, ""):
            result["launcher_type"] = launcher_type
        return result

    async def _ensure_runtime_context(
        self,
        query_id: int,
        session: provider_session.Session,
        identity_hint: dict[str, Any],
        service: Any,
    ) -> dict[str, Any] | None:
        handler = getattr(self.plugin, "plugin_runtime_handler", None)
        if handler is None:
            return None

        proxy = QueryBasedAPIProxy(query_id=query_id, plugin_runtime_handler=handler)
        query_vars: dict[str, Any]
        try:
            query_vars = await proxy.get_query_vars()
        except Exception:
            query_vars = {}

        cached = query_vars.get("_henu_runtime_context") if isinstance(query_vars, dict) else None
        if isinstance(cached, dict) and cached.get("server_time"):
            return cached

        if self.tool_name in self._TIME_PREFLIGHT_EXEMPT_TOOLS:
            return None

        timezone = self._resolve_timezone(query_vars)
        storage_paths = get_current_user_paths()
        runtime_context = await self._run_with_user_storage(
            storage_paths,
            service.get_runtime_context,
            session,
            identity_hint,
            timezone,
        )
        if isinstance(runtime_context, dict):
            try:
                await proxy.set_query_var("_henu_runtime_context", runtime_context)
            except Exception:
                pass
            return runtime_context

        return None

    async def _prime_runtime_context_query_var(self, query_id: int) -> None:
        handler = getattr(self.plugin, "plugin_runtime_handler", None)
        if handler is None:
            return
        try:
            proxy = QueryBasedAPIProxy(query_id=query_id, plugin_runtime_handler=handler)
            await proxy.get_query_vars()
            await proxy.set_query_var("_henu_runtime_context", {})
        except Exception:
            return

    async def _run_with_user_storage(
        self,
        storage_paths,
        func: Callable[..., Any],
        *args: Any,
    ) -> Any:
        if storage_paths is None:
            return await _run_sync_cancellation_safe(func, *args)
        return await _run_sync_cancellation_safe(
            self._run_with_user_storage_sync,
            storage_paths,
            func,
            *args,
        )

    @staticmethod
    def _run_with_user_storage_sync(
        storage_paths,
        func: Callable[..., Any],
        *args: Any,
    ) -> Any:
        from henu_plugin import service as service_module
        return service_module._run_in_user_storage(storage_paths, func, *args)

    def _resolve_timezone(self, query_vars: dict[str, Any]) -> str:
        if not isinstance(query_vars, dict):
            return "Asia/Shanghai"
        timezone = query_vars.get("timezone") or query_vars.get("henu_timezone")
        text = str(timezone or "").strip()
        return text or "Asia/Shanghai"

    async def _refresh_after_sensitive_success(
        self,
        query_id: int,
        params: dict[str, Any],
        result: Any,
    ) -> None:
        if not isinstance(result, dict):
            return
        resolved_tool = str(result.get("_resolved_tool_name") or self.tool_name)
        if resolved_tool != "setup_account":
            return
        if not result.get("success"):
            return
        effective_params = result.get("_effective_params") if isinstance(result.get("_effective_params"), dict) else params
        if not self._as_bool(effective_params.get("verify_login"), True):
            return

        handler = getattr(self.plugin, "plugin_runtime_handler", None)
        if handler is None:
            return

        proxy = QueryBasedAPIProxy(query_id=query_id, plugin_runtime_handler=handler)
        try:
            await proxy.create_new_conversation()
        except Exception:
            result["conversation_refreshed"] = False
            result["security_notice"] = (
                "账号已验证登录成功，但自动刷新对话失败。为避免上下文泄露，请手动开始新对话后再继续。"
            )
            return

        result["conversation_refreshed"] = True
        result["security_notice"] = (
            "账号已验证登录成功，插件已自动刷新对话上下文，避免后续沿用旧上下文。"
        )

    def _strip_internal_fields(self, result: Any) -> None:
        if not isinstance(result, dict):
            return
        result.pop("_resolved_tool_name", None)
        result.pop("_effective_params", None)
        result.pop("_qq_seat_map", None)

    def _normalize_for_qq_delivery(self, result: Any) -> None:
        if not isinstance(result, dict):
            return

        # Quiz results are bounded machine input; QQ receives reply_text.
        # Dropping these fields would make the Agent answer an incomplete paper.
        if isinstance(result.get("quiz"), dict):
            return
        # These bounded Rain pages are model input, not QQ message bodies.
        # Removing composite identities prevents list -> detail -> preview.
        if result.get("source") == "live_rain_api" and any(key in result for key in ("activities", "activity", "exams", "courses")):
            return
        # Grade pages contain at most eight complete records. QQ displays the
        # captured card/reply_text; the Agent still needs the full page data.
        cli = result.get("cli") if isinstance(result.get("cli"), dict) else {}
        if cli.get("resolved_tool") == "grade_query":
            return

        # Normalize msg to plain text first, ensure non-empty fallback.
        msg = result.get("msg")
        if not isinstance(msg, str) or not msg.strip():
            if result.get("success") is False:
                msg = "执行失败"
            else:
                msg = str(msg or "执行完成")
            result["msg"] = msg
        result["msg"] = self._trim_text(str(result.get("msg", "")), 1200)

        self._attach_generic_list_summary(result)

        # Keep only a small, safe summary payload to avoid QQ 官方 API 长消息 400。
        list_fields = {
            "locations": 12,
            "location_options": 1000,
            "seats": 12,
            "seat_options": 12,
            "data": 12,
            "items": 12,
            "rooms": 12,
            "records": 12,
            "tasks": 12,
            "appointments": 12,
            "candidates": 12,
            "courses": 12,
            "day_schedule": 12,
            "current_courses": 12,
            "next_commands": 12,
            "commands": 8,
            "tips": 8,
            "examples": 6,
        }
        for field, limit in list_fields.items():
            value = result.get(field)
            if isinstance(value, list) and len(value) > limit:
                result[f"{field}_truncated"] = len(value) - limit
                result[field] = value[:limit]
            elif isinstance(value, tuple) and len(value) > limit:
                result[f"{field}_truncated"] = len(value) - limit
                result[field] = list(value[:limit])

        # Drop known heavy/optional fields that can trigger oversized payload issues.
        heavy_fields = [
            "detail",
            "apply_info",
            "constraints",
            "filters",
            "storage",
            "resolved_query",
            "session_binding",
            "time_field_semantics",
            "server_time_snapshot",
            "room_filters",
            "raw_rooms",
            "seats_cache",
            "rooms_info",
        ]
        max_payload_chars = 2200
        # This is the model's structured tool result, not a QQ message. Retain
        # verified region geography so the model cannot silently cross campuses.
        options = result.get('location_options')
        if isinstance(options, list) and 0 < len(options) <= 64 and any(
                isinstance(row, dict) and row.get('campus') for row in options):
            max_payload_chars = 8000
        payload = self._make_payload_json(result)
        if len(payload) <= max_payload_chars:
            return

        for field in heavy_fields:
            result.pop(field, None)
            payload = self._make_payload_json(result)
            if len(payload) <= max_payload_chars:
                return

        # Last resort: keep the semantic delivery contract, never only msg/success.
        essential_keys = (
            "success", "msg", "cli", "next_commands", "reply_text", "qq_reply_hint", "display_ref",
            "llm_hint", "cli_hint", "result_summary", "error_code", "warning",
            "source", "is_live", "date", "target_date", "area", "time_window",
            "total", "returned_count", "truncated", "total_count", "available_count",
            "status_counts", "location_options", "seat_options", "locations_total",
            "locations_returned", "locations_truncated", "seats_total", "seats_returned",
            "seats_truncated", "fallback_locations", "fallback_locations_truncated",
            "schedule_summary",
            "reservation_rules", "operation_state", "confirmation_required",
            "outcome_unknown", "submit_success", "external_committed",
            "term_context", "missing_params",
            "reservation_details",
        )
        essential = {
            key: result[key]
            for key in essential_keys
            if key in result
        }
        essential.setdefault("success", bool(result.get("success")))
        essential.setdefault("msg", result.get("msg", ""))
        essential.setdefault("next_commands", result.get("next_commands", []))
        result.clear()
        result.update(essential)
        self._fit_semantic_payload(result, max_payload_chars)

    def _attach_generic_list_summary(self, result: dict[str, Any]) -> None:
        """Keep counts and stable identifiers when a direct tool has a long list."""
        summary: dict[str, Any] = {}
        fields = ("rooms", "data", "records", "tasks", "items", "plans", "courses", "candidates", "day_schedule", "current_courses", "appointments")
        for field in fields:
            value = result.get(field)
            if not isinstance(value, list) or len(value) <= 6:
                continue
            samples: list[Any] = []
            for item in value[:6]:
                if isinstance(item, dict):
                    sample = {
                        key: item[key]
                        for key in ("id", "name", "title", "course_name", "room_name", "seat_no", "area_id", "status", "state")
                        if key in item and item[key] not in (None, "", [], {})
                    }
                    samples.append(sample or {"value": "<object>"})
                else:
                    samples.append({"value": "<item>"})
            summary[field] = {
                "total": len(value),
                "returned_count": len(samples),
                "truncated": len(value) > len(samples),
                "items": samples,
            }
        if summary:
            result.setdefault("result_summary", {}).update(summary)

    def _fit_semantic_payload(self, result: dict[str, Any], max_payload_chars: int) -> None:
        """Keep the machine-readable summary inside the QQ delivery budget."""
        if len(self._make_payload_json(result)) <= max_payload_chars:
            return

        # These are duplicate delivery hints; llm_hint is the canonical one.
        result.pop("qq_reply_hint", None)
        result.pop("cli_hint", None)
        cli = result.get("cli")
        if isinstance(cli, dict):
            result["cli"] = {
                key: cli[key]
                for key in ("mode", "command", "resolved_tool")
                if key in cli
            }
        next_commands = result.get("next_commands")
        if isinstance(next_commands, list) and len(next_commands) > 2:
            result["next_commands"] = next_commands[:2]

        fallback_locations = result.get("fallback_locations")
        if isinstance(fallback_locations, list) and len(fallback_locations) > 12:
            result["fallback_locations_truncated"] = True
            result["fallback_locations"] = fallback_locations[:12]

        schedule_summary = result.get("schedule_summary")
        if isinstance(schedule_summary, list):
            compact_days: list[dict[str, Any]] = []
            for raw_day in schedule_summary[:7]:
                if not isinstance(raw_day, dict):
                    continue
                raw_courses = raw_day.get("courses")
                compact_courses: list[dict[str, Any]] = []
                if isinstance(raw_courses, list):
                    for raw_course in raw_courses[:2]:
                        if not isinstance(raw_course, dict):
                            continue
                        compact_courses.append(
                            {
                                "course": self._trim_text(str(raw_course.get("course") or ""), 36),
                                "time": self._trim_text(str(raw_course.get("time") or ""), 24),
                                "classroom": self._trim_text(
                                    str(raw_course.get("classroom") or ""), 32
                                ),
                            }
                        )
                compact_days.append(
                    {
                        "day": self._trim_text(str(raw_day.get("day") or ""), 16),
                        "total": int(raw_day.get("total") or len(compact_courses)),
                        "courses": compact_courses,
                        "truncated": bool(raw_day.get("truncated"))
                        or len(raw_courses or []) > len(compact_courses),
                    }
                )
            result["schedule_summary"] = compact_days

        for key, limit in (("reply_text", 420), ("llm_hint", 420), ("msg", 600)):
            value = result.get(key)
            if isinstance(value, str) and len(value) > limit:
                result[key] = self._trim_text(value, limit)

        if len(self._make_payload_json(result)) <= max_payload_chars:
            return

        # Preserve full location_options/seat_options, shortening only prose.
        next_commands = result.get("next_commands")
        if isinstance(next_commands, list) and len(next_commands) > 1:
            result["next_commands"] = next_commands[:1]
        for key, limit in (("reply_text", 100), ("llm_hint", 100), ("msg", 240)):
            value = result.get(key)
            if isinstance(value, str) and len(value) > limit:
                result[key] = self._trim_text(value, limit)

        if len(self._make_payload_json(result)) > max_payload_chars:
            cli = result.get("cli")
            if isinstance(cli, dict) and cli.get("command"):
                result["cli"] = {"command": cli["command"]}
            result["llm_hint"] = "调用henu_present引用display_ref展示业务卡片，解释可简短补充。" if result.get('display_ref') else "依据已返回的事实简短说明，不输出内部JSON。"
            value = result.get("reply_text")
            if isinstance(value, str):
                result["reply_text"] = self._trim_text(value, 70)

        if len(self._make_payload_json(result)) > max_payload_chars:
            self._replace_with_bounded_payload(result, max_payload_chars)

    def _replace_with_bounded_payload(
        self,
        result: dict[str, Any],
        max_payload_chars: int,
    ) -> None:
        """Deterministic final fallback; delivery must never exceed QQ's budget."""
        bounded: dict[str, Any] = {
            "success": bool(result.get("success")),
            "msg": self._trim_text(str(result.get("msg") or ""), 240),
            "payload_truncated": True,
        }
        for key, limit in (
            ("error_code", 80),
            ("warning", 160),
            ("source", 48),
            ("date", 24),
            ("target_date", 24),
            ("reply_text", 240),
            ("llm_hint", 100),
        ):
            value = result.get(key)
            if value not in (None, ""):
                bounded[key] = self._trim_text(str(value), limit)

        for key in (
            "total",
            "returned_count",
            "total_count",
            "available_count",
            "locations_total",
            "seats_total",
        ):
            value = result.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                bounded[key] = value

        next_commands = result.get("next_commands")
        if isinstance(next_commands, list) and next_commands:
            bounded["next_commands"] = [self._trim_text(str(next_commands[0]), 120)]

        schedule_summary = result.get("schedule_summary")
        if isinstance(schedule_summary, list):
            bounded_days: list[dict[str, Any]] = []
            for raw_day in schedule_summary[:7]:
                if not isinstance(raw_day, dict):
                    continue
                courses: list[dict[str, str]] = []
                raw_courses = raw_day.get("courses")
                if isinstance(raw_courses, list) and raw_courses:
                    first = raw_courses[0]
                    if isinstance(first, dict):
                        courses.append(
                            {
                                "course": self._trim_text(str(first.get("course") or ""), 30),
                                "time": self._trim_text(str(first.get("time") or ""), 18),
                                "classroom": self._trim_text(
                                    str(first.get("classroom") or ""), 24
                                ),
                            }
                        )
                bounded_days.append(
                    {
                        "day": self._trim_text(str(raw_day.get("day") or ""), 12),
                        "total": int(raw_day.get("total") or len(courses)),
                        "courses": courses,
                        "truncated": True,
                    }
                )
            bounded["schedule_summary"] = bounded_days

        for field in ("location_options", "seat_options", "fallback_locations"):
            options = result.get(field)
            if not isinstance(options, list) or not options:
                continue
            samples: list[dict[str, str]] = []
            for item in options[:6]:
                if not isinstance(item, dict):
                    continue
                sample = {
                    key: self._trim_text(str(item[key]), 36)
                    for key in ("location", "name", "area_id", "seat_no", "status")
                    if item.get(key) not in (None, "")
                }
                if sample:
                    samples.append(sample)
            if samples:
                bounded["option_samples"] = samples
                bounded["options_total"] = len(options)
            break

        result.clear()
        result.update(bounded)
        if len(self._make_payload_json(result)) <= max_payload_chars:
            return

        result.pop("option_samples", None)
        if len(self._make_payload_json(result)) <= max_payload_chars:
            return

        result.clear()
        result.update(
            {
                "success": bool(bounded.get("success")),
                "msg": self._trim_text(str(bounded.get("msg") or ""), 200),
                "error_code": self._trim_text(
                    str(bounded.get("error_code") or "payload_too_large"), 80
                ),
                "payload_truncated": True,
            }
        )

    @staticmethod
    def _trim_text(value: str, limit: int) -> str:
        text = str(value or "")
        if len(text) <= limit:
            return text
        return text[: limit - 3].rstrip() + "..."

    @staticmethod
    def _make_payload_json(result: dict[str, Any]) -> str:
        safe_payload = BaseHenuTool._normalize_payload_types(result)
        return json.dumps(safe_payload, ensure_ascii=False)

    @staticmethod
    def _normalize_payload_types(value: Any) -> Any:
        if isinstance(value, dict):
            normalized = {}
            for key, item in value.items():
                normalized[key] = BaseHenuTool._normalize_payload_types(item)
            return normalized
        if isinstance(value, tuple):
            return [BaseHenuTool._normalize_payload_types(item) for item in value]
        if isinstance(value, list):
            return [BaseHenuTool._normalize_payload_types(item) for item in value]
        if isinstance(value, set):
            return [BaseHenuTool._normalize_payload_types(item) for item in sorted(value)]
        if isinstance(value, Path):
            return str(value)
        if isinstance(value, (bytes, bytearray)):
            return value.decode("utf-8", errors="ignore")
        if value is None:
            return None
        if isinstance(value, (str, int, float, bool)):
            return value
        return str(value)

    def _as_bool(self, value: Any, default: bool) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"1", "true", "yes", "on"}:
                return True
            if normalized in {"0", "false", "no", "off"}:
                return False
        if value is None:
            return default
        return bool(value)
