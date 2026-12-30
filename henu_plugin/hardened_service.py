"""Production hardening overrides for the LangBot plugin service."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from henu_mcp import api as henu_api
from henu_mcp.tools import server_impl
from henu_mcp.core.schedule_cleaner import WEEKDAY_ORDER
from henu_plugin import service as _base
from henu_plugin.cache import (
    LIBRARY_QUERY_CACHE,
    SCHEDULE_CACHE,
    SEMINAR_QUERY_CACHE,
)


SCHEDULE_SNAPSHOT_MAX_AGE_SECONDS = 24 * 60 * 60


def _read_schedule_snapshot(path: Path) -> tuple[str, dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "missing", {}
    except (OSError, ValueError):
        return "invalid", {}
    schedule = data.get("schedule") if isinstance(data, dict) else None
    if (
        not isinstance(schedule, dict)
        or not schedule
        or not set(schedule).issubset(WEEKDAY_ORDER)
        or any(
            not isinstance(items, list)
            or any(not isinstance(item, dict) or not str(item.get("course") or "").strip() for item in items)
            for items in schedule.values()
        )
    ):
        return "invalid", {}
    try:
        generated = dt.datetime.fromisoformat(str(data.get("generated_at") or ""))
        if generated.tzinfo is None:
            generated = generated.replace(tzinfo=dt.timezone(dt.timedelta(hours=8)))
        age = time.time() - generated.timestamp()
    except (ValueError, OverflowError, OSError):
        return "expired", data
    state = "fresh" if -300 <= age <= SCHEDULE_SNAPSHOT_MAX_AGE_SECONDS else "expired"
    return state, data


class HardenedHenuPluginService(_base.HenuPluginService):
    """Keep the legacy business surface while fixing request/runtime boundaries."""

    CAMPUS_TIMEZONE = "Asia/Shanghai"

    def run_tool(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            return super().run_tool(*args, **kwargs)
        except (RuntimeError, ValueError) as exc:
            return {
                "success": False,
                "error_code": "identity_or_storage_context_invalid",
                "msg": str(exc),
            }

    async def run_tool_async(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            return await super().run_tool_async(*args, **kwargs)
        except (RuntimeError, ValueError) as exc:
            return {
                "success": False,
                "error_code": "identity_or_storage_context_invalid",
                "msg": str(exc),
            }

    def _resolve_identity(self, session, identity_hint=None):
        return super()._resolve_identity(
            session,
            identity_hint=identity_hint or {},
        )

    @classmethod
    def _effective_timezone(cls, requested: str) -> tuple[str, bool]:
        text = str(requested or cls.CAMPUS_TIMEZONE).strip() or cls.CAMPUS_TIMEZONE
        try:
            ZoneInfo(text)
            return text, False
        except Exception:
            return cls.CAMPUS_TIMEZONE, True

    def get_time_snapshot(self, timezone: str = CAMPUS_TIMEZONE) -> dict[str, Any]:
        requested = str(timezone or self.CAMPUS_TIMEZONE).strip() or self.CAMPUS_TIMEZONE
        effective, fallback = self._effective_timezone(requested)
        snapshot = henu_api.get_server_time(timezone=effective)
        if not isinstance(snapshot, dict):
            return {
                "success": False,
                "timezone_requested": requested,
                "timezone_effective": effective,
                "fallback_used": fallback,
                "msg": "获取服务器时间失败",
            }
        result = dict(snapshot)
        result["timezone_requested"] = requested
        result["timezone_effective"] = effective
        result["fallback_used"] = fallback
        result["timezone"] = effective
        return result

    def get_runtime_context(
        self,
        session,
        identity_hint=None,
        timezone=CAMPUS_TIMEZONE,
    ):
        account_context = self.get_sender_account_context(
            session,
            identity_hint=identity_hint,
        )
        server_time = self.get_time_snapshot(timezone=timezone)
        return {
            "success": bool(
                account_context.get("success", True)
                and server_time.get("success", True)
            ),
            "binding": account_context.get("binding") or {},
            "account": account_context.get("account") or {},
            "server_time": server_time,
        }

    def _finalize_cli_result(self, result: dict[str, Any]) -> dict[str, Any]:
        return self._sanitize_cli_examples(super()._finalize_cli_result(result))

    @classmethod
    def _sanitize_cli_examples(cls, value: Any) -> Any:
        if isinstance(value, dict):
            return {key: cls._sanitize_cli_examples(item) for key, item in value.items()}
        if isinstance(value, list):
            return [cls._sanitize_cli_examples(item) for item in value]
        if isinstance(value, tuple):
            return [cls._sanitize_cli_examples(item) for item in value]
        if isinstance(value, str):
            return value.replace("2026-03-30", "YYYY-MM-DD")
        return value

    @staticmethod
    def _schedule_revision(paths: Any) -> str:
        candidates = []
        if paths is not None:
            source_paths = [getattr(paths, "schedule_file", None)]
            if getattr(paths, "output_dir", None):
                source_paths.append(paths.output_dir / "schedule_clean_latest.json")
            for path in source_paths:
                if isinstance(path, Path) and path.exists():
                    stat = path.stat()
                    candidates.append(f"{stat.st_mtime_ns}:{stat.st_size}")
        return "|".join(candidates) or "none"

    def _restore_schedule_from_storage(self) -> Any:
        paths = _base.get_current_user_paths()
        if not paths or not paths.output_dir:
            return paths
        target = paths.output_dir / "schedule_clean_latest.json"
        if not target.exists() and paths.schedule_file.exists():
            try:
                state, schedule_data = _read_schedule_snapshot(paths.schedule_file)
                bound_sid = str(server_impl._effective_profile().get("student_id") or "").strip()
                if state in {"fresh", "expired"} and bound_sid and str(schedule_data.get("_subject_student_id") or "").strip() == bound_sid:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(
                        json.dumps(schedule_data, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
            except OSError:
                pass
        return paths

    def _refresh_schedule_if_needed(self, paths: Any, *, auto_calibrate: bool) -> dict[str, Any] | None:
        if not paths or not paths.output_dir:
            return None
        latest = paths.output_dir / "schedule_clean_latest.json"
        state, _snapshot = _read_schedule_snapshot(latest)
        if state == "fresh":
            return None
        profile = server_impl._effective_profile()
        bound = bool(_base._text(profile.get("student_id")))
        if not bound or not profile.get("password"):
            return {
                "success": False,
                "error_code": "account_required",
                "account_bound": bound,
                "msg": "缺少可用账号，请先在安全界面绑定账号",
            }
        refreshed = self._sync_schedule({"auto_calibrate": auto_calibrate})
        if not refreshed.get("success"):
            failure = dict(refreshed)
            failure["account_bound"] = True
            failure["schedule_refresh_reason"] = state
            failure["error_code"] = (
                _base._text(failure.get("error_code"))
                or _base._text((failure.get("auth") or {}).get("error_code"))
                or "schedule_sync_failed"
            )
            failure["msg"] = f"账号已绑定，课表同步失败：{_base._text(failure.get('msg')) or '未获取可用数据'}"
            return failure
        if _read_schedule_snapshot(latest)[0] != "fresh":
            return {
                "success": False,
                "error_code": "schedule_refresh_incomplete",
                "account_bound": True,
                "msg": "账号已绑定，但同步未生成可用课表，请稍后重试",
            }
        return None

    def _schedule_query(self, params: dict[str, Any]) -> dict[str, Any]:
        identity = getattr(_base._CURRENT_IDENTITY, "value", None)
        view = (_base._text(params.get("view")) or "current").lower()
        if view not in {"current", "day", "week", "full"}:
            return {"success": False, "msg": "view 仅支持 current/day/week/full"}
        requested_timezone = (
            _base._text(params.get("timezone")) or self.CAMPUS_TIMEZONE
        )
        timezone, fallback = self._effective_timezone(requested_timezone)
        target_date = _base._text(params.get("target_date")) or ""
        auto_calibrate = _base._bool(params.get("auto_calibrate"), True)
        paths = self._restore_schedule_from_storage()
        failure = self._refresh_schedule_if_needed(paths, auto_calibrate=auto_calibrate)
        if failure is not None:
            return failure

        cache_key = ""
        if identity and view in {"week", "full"}:
            calendar_date = (
                (self.get_time_snapshot(timezone).get("teaching_week") or {}).get("date", "")
                if view == "week" else ""
            )
            cache_key = (
                f"user:{identity.storage_key}:schedule:{view}:{server_impl._now_dt(timezone).date().isoformat()}:"
                f"{timezone}:{int(auto_calibrate)}:{self._schedule_revision(paths)}:{calendar_date}"
            )
            cached = SCHEDULE_CACHE.get(cache_key)
            if cached is not None:
                return cached

        result = henu_api.schedule_query(
            view=view,
            timezone=timezone,
            target_date=target_date,
            auto_calibrate=auto_calibrate,
        )
        if isinstance(result, dict):
            result.setdefault("timezone_requested", requested_timezone)
            result.setdefault("timezone_effective", timezone)
            result.setdefault("timezone_fallback_used", fallback)

        if cache_key and isinstance(result, dict) and result.get("success"):
            SCHEDULE_CACHE.set(cache_key, result, ttl_seconds=300.0)
        return result

    @staticmethod
    def _params_digest(params: dict[str, Any]) -> str:
        encoded = json.dumps(
            params,
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _library_query(self, params: dict[str, Any]) -> dict[str, Any]:
        identity = getattr(_base._CURRENT_IDENTITY, "value", None)
        normalized = {
            "view": (_base._text(params.get("view")) or "current").strip().lower(),
            "record_type": _base._text(params.get("record_type")) or "1",
            "page": _base._int(params.get("page"), 1),
            "limit": _base._int(params.get("limit"), 20),
            "target_date": _base._text(params.get("target_date")),
            "location": _base._text(params.get("location")),
            "area_id": _base._text(params.get("area_id")),
            "preferred_time": _base._text(params.get("preferred_time")) or "08:00",
            "preferred_end_time": _base._text(params.get("preferred_end_time")),
        }
        view = normalized["view"]
        cache_key = ""
        if identity and view in {"locations", "seats"}:
            cache_key = (
                f"user:{identity.storage_key}:library:{self._params_digest(normalized)}"
            )
            cached = LIBRARY_QUERY_CACHE.get(cache_key)
            if cached is not None:
                return cached

        if view == "plan":
            normalized["view"] = "seats"
        result = henu_api.library_query(**normalized)
        if view == "plan" and isinstance(result, dict) and params.get("seat_no"):
            target = str(params["seat_no"]).lstrip("0") or "0"
            result = dict(result)
            result["seats"] = [
                seat
                for seat in result.get("seats", [])
                if (str(seat.get("no") or seat.get("seat_no") or "").lstrip("0") or "0")
                == target
            ]
            result["returned_count"] = len(result["seats"])
        if cache_key and isinstance(result, dict) and result.get("success"):
            LIBRARY_QUERY_CACHE.set(
                cache_key,
                result,
                ttl_seconds=20.0 if view == "seats" else 60.0,
            )
        return result

    def _seminar_query(self, params: dict[str, Any]) -> dict[str, Any]:
        identity = getattr(_base._CURRENT_IDENTITY, "value", None)
        normalized = {
            "view": _base._text(params.get("view")) or "rooms",
            "target_date": _base._text(params.get("target_date")) or "",
            "members": _base._int(params.get("members"), 0),
            "name": _base._text(params.get("name")),
            "room": _base._text(params.get("room")),
            "start_time": _base._text(params.get("start_time")),
            "end_time": _base._text(params.get("end_time")),
            "library_ids": _base._text(params.get("library_ids")),
            "library_names": _base._text(params.get("library_names")),
            "floor_ids": _base._text(params.get("floor_ids")),
            "floor_names": _base._text(params.get("floor_names")),
            "category_ids": _base._text(params.get("category_ids")),
            "category_names": _base._text(params.get("category_names")),
            "boutique_ids": _base._text(params.get("boutique_ids")),
            "boutique_names": _base._text(params.get("boutique_names")),
            "page": _base._int(params.get("page"), 1),
            "area_id": _base._text(params.get("area_id")),
            "record_type": _base._text(params.get("record_type")) or "1",
            "limit": _base._int(params.get("limit"), 20),
            "mode": _base._text(params.get("mode")) or "books",
            "status": _base._text(params.get("status")),
        }
        view = str(normalized["view"])
        cache_key = ""
        if identity and view in {"rooms", "filters", "detail"}:
            cache_key = (
                f"user:{identity.storage_key}:seminar:{self._params_digest(normalized)}"
            )
            cached = SEMINAR_QUERY_CACHE.get(cache_key)
            if cached is not None:
                return cached

        result = henu_api.seminar_query(**normalized)
        if cache_key and isinstance(result, dict) and result.get("success"):
            SEMINAR_QUERY_CACHE.set(cache_key, result, ttl_seconds=30.0)
        return result

    def _smart_course_selection(self, params: dict[str, Any]) -> dict[str, Any]:
        bounded = dict(params or {})
        requested = _base._int(bounded.get("max_combinations"), 200000)
        if requested > 250000:
            return {
                "success": False,
                "error_code": "limit_exceeded",
                "msg": "max_combinations 不能超过 250000。",
            }
        bounded["max_combinations"] = max(1, requested)
        bounded["top_k"] = max(
            1, min(10, _base._int(bounded.get("top_k"), 3))
        )
        return super()._smart_course_selection(bounded)

    def _course_monitor_limit_error(
        self,
        params: dict[str, Any],
    ) -> dict[str, Any] | None:
        max_checks = _base._int(params.get("max_checks"), 1)
        duration = _base._int(params.get("duration_seconds"), 0)
        if max_checks > 3 or duration > 180:
            return {
                "success": False,
                "error_code": "limit_exceeded",
                "msg": "LangBot 同步 Tool 最多检查 3 次或运行 180 秒；长期监控请使用外部任务。",
            }
        return None

    def _course_monitor_run(self, params: dict[str, Any]) -> dict[str, Any]:
        limit_error = self._course_monitor_limit_error(params)
        if limit_error is not None:
            return limit_error
        return super()._course_monitor_run(params)

    def _library_reserve(self, params: dict[str, Any]) -> dict[str, Any]:
        attempts = _base._int(params.get("max_attempts"), 1)
        interval = _base._int(params.get("retry_interval_seconds"), 2)
        if attempts > 30 or interval > 10:
            return {
                "success": False,
                "error_code": "limit_exceeded",
                "msg": "单次确认最多尝试 30 次，重试间隔最多 10 秒。",
            }
        return super()._library_reserve(params)
