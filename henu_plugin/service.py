from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import os
import re
import shlex
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from langbot_plugin.api.entities.builtin.provider import session as provider_session

import mcp_server
from campus_core import electricity_client
from henu_mcp import runtime as henu_runtime
from henu_mcp.tools import server_impl
from henu_plugin.cache import (
    ACCOUNT_CONTEXT_CACHE,
    LIBRARY_QUERY_CACHE,
    RUNTIME_CONTEXT_CACHE,
    SCHEDULE_CACHE,
    SEMINAR_QUERY_CACHE,
    SERVER_TIME_CACHE,
    TTLCache,
    get_cache_stats,
    invalidate_account_cache,
    invalidate_schedule_cache,
    invalidate_user_cache,
)
from henu_plugin.cli import (
    CliCommandSpec,
    build_help_payload,
    build_next_commands,
    inspect_cli_command,
    redact_cli_command,
    redact_cli_params,
)
from henu_plugin.storage_adapter import (
    SHARED_CALIBRATION_FILE,
    SHARED_PERIOD_TIME_FILE,
    SHARED_XIQUEER_FILE,
)
from henu_plugin import yuketang_config
from henu_plugin import bridge_client
from henu_plugin.kit_client import ENV_FILE
from henu_plugin.yuketang_catalog import CatalogError, RainCatalog, resolve_classroom
from henu_plugin.yuketang_quiz import QUIZ_WRITE_AUTH, QuizError, RainQuiz


_RUNTIME_STATE_LOCK = threading.RLock()
_CURRENT_IDENTITY: threading.local = threading.local()
_ELECTRICITY_COOLDOWN = TTLCache[bool](default_ttl=10)
# ponytail: 一个运营会话共用一个工作线程。实例内忙时直接退回，避免占用课表线程。
_ELECTRICITY_WORKER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="electricity")
_ELECTRICITY_SLOT = threading.BoundedSemaphore(1)
_ELECTRICITY_QUERY_SECONDS = 20.0


@dataclass(frozen=True)
class SessionIdentity:
    qq: str
    storage_key: str
    launcher_type: str
    launcher_id: str
    sender_id: str


# Context-local storage for current user paths.
# `asyncio.to_thread()` propagates contextvars, but not thread-local values.
_CURRENT_USER_PATHS: contextvars.ContextVar["UserStoragePaths | None"] = contextvars.ContextVar(
    "henu_current_user_paths",
    default=None,
)


def _run_in_user_storage(
    paths: "UserStoragePaths | None",
    func: Callable[..., Any],
    *args: Any,
) -> Any:
    """Execute a sync function under user storage paths.

    This reuses HenuPluginService._activate_user_storage for the actual
    global-path activation, including the shared _RUNTIME_STATE_LOCK logic.
    """
    if paths is None:
        return func(*args)

    service = HenuPluginService(Path(__file__).resolve().parent)
    with service._activate_user_storage(paths):
        return func(*args)


def set_current_user_paths(paths: "UserStoragePaths | None") -> None:
    """Set the current user's storage paths for the active execution context."""
    _CURRENT_USER_PATHS.set(paths)


def get_current_user_paths() -> "UserStoragePaths | None":
    """Get the current user's storage paths."""
    return _CURRENT_USER_PATHS.get()


@dataclass(frozen=True)
class UserStoragePaths:
    user_root: Path
    profile_file: Path
    xk_cookie_file: Path
    library_cookie_file: Path
    seminar_signin_task_file: Path
    schedule_file: Path
    yunfz_token_file: Path
    cas_cookie_file: Path
    yuketang_config_file: Path
    output_dir: Path
    shared_data_dir: Path  # 公共共享缓存目录（data/shared/）


def _text(value: Any, *, strip: bool = True) -> str:
    result = str(value or "")
    return result.strip() if strip else result


def _bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default

    lowered = _text(value).lower()
    if lowered in {"1", "true", "yes", "y", "on"}:
        return True
    if lowered in {"0", "false", "no", "n", "off"}:
        return False
    return default


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clean_session_id(value: Any) -> str:
    text = _text(value)
    return "" if text in {"", "0", "None", "none"} else text


def _electricity_context_path() -> Path | None:
    """运营者导入的云缴费上下文；相对路径以插件根目录为准。"""
    value = os.environ.get("HENU_ELECTRICITY_CONTEXT", "")
    if not value:
        with contextlib.suppress(FileNotFoundError):
            for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
                key, sep, raw = line.partition("=")
                if sep and key.strip() == "HENU_ELECTRICITY_CONTEXT":
                    value = (shlex.split(raw, comments=True) or [""])[0]
    return ENV_FILE.parent / Path(value.strip()).expanduser() if value.strip() else None


class HenuPluginService:
    def __init__(self, base_dir: Path):
        self.base_dir = base_dir
        # Storage is managed via LangBot Storage API
        # User paths are set via set_current_user_paths() before tool execution

        self._tool_dispatch: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "henu_cli": self._henu_cli,
            "setup_account": self._setup_account,
            "preferences": self._preferences,
            "sync_schedule": self._sync_schedule,
            "smart_course_selection": self._smart_course_selection,
            "smart_course_select": self._smart_course_select,
            "schedule_query": self._schedule_query,
            "grade_query": self._grade_query,
            "course_selection_query": self._course_selection_query,
            "course_selection_plan": self._course_selection_plan,
            "course_selection_submit": self._course_selection_submit,
            "course_monitor_config": self._course_monitor_config,
            "course_monitor_once": self._course_monitor_once,
            "course_monitor_run": self._course_monitor_run,
            "course_monitor_notify_test": self._course_monitor_notify_test,
            "library_query": self._library_query,
            "library_reserve": self._library_reserve,
            "library_auto_signin": self._library_auto_signin,
            "library_cancel": self._library_cancel,
            "seminar_group": self._seminar_group,
            "seminar_query": self._seminar_query,
            "seminar_reserve": self._seminar_reserve,
            "seminar_signin": self._seminar_signin,
            "seminar_cancel": self._seminar_cancel,
            "set_calibration_source": self._set_calibration_source,
            "system_status": self._system_status,
            "yunfz_leave_query": self._yunfz_leave_query,
            "yunfz_signin_query": self._yunfz_signin_query,
            "yunfz_checksleep_query": self._yunfz_checksleep_query,
            "yunfz_activity_query": self._yunfz_activity_query,
            "yunfz_collection_query": self._yunfz_collection_query,
            "empty_classroom_query": self._empty_classroom_query,
            "empty_classroom_sync": self._empty_classroom_sync,
            "resource_registry_query": self._resource_registry_query,
            "resource_registry_sync": self._resource_registry_sync,
            "electricity_query": self._electricity_query,
            "yuketang_status": self._yuketang_status,
            "yuketang_courses": self._yuketang_courses,
            "yuketang_exam_list": self._yuketang_exam_list,
            "yuketang_browse": self._yuketang_browse,
            "yuketang_activity_show": self._yuketang_activity_show,
            "yuketang_quiz_show": self._yuketang_quiz,
            "yuketang_quiz_question": self._yuketang_quiz,
            "yuketang_quiz_start": self._yuketang_quiz,
            "yuketang_quiz_save": self._yuketang_quiz,
            "yuketang_quiz_submit": self._yuketang_quiz,
            "yuketang_quiz_preview": self._yuketang_quiz,
            "yuketang_quiz_result": self._yuketang_quiz,
            "yuketang_config_show": self._yuketang_config_show,
            "yuketang_set_enabled": self._yuketang_set_enabled,
            "yuketang_domain_set": self._yuketang_domain_set,
            "yuketang_lesson_set": self._yuketang_lesson_set,
            "yuketang_exam_set": self._yuketang_exam_set,
            "yuketang_list_update": self._yuketang_list_update,
            "yuketang_start_time": self._yuketang_start_time,
            "yuketang_set_token": self._yuketang_set_token,
            "yuketang_account_set": self._yuketang_account_set,
            "yuketang_login": self._yuketang_login,
            "yuketang_logout": self._yuketang_logout,
        }

    def get_sender_account_context(
        self,
        session: provider_session.Session,
        identity_hint: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        identity = self._resolve_identity(session, identity_hint=identity_hint or {})
        cache_key = f"user:{identity.storage_key}:account_context"

        cached = ACCOUNT_CONTEXT_CACHE.get(cache_key)
        if cached is not None:
            return cached

        paths = self._build_storage_paths(identity)

        try:
            with self._activate_user_storage(paths):
                account_wrapper = mcp_server.show_account()
        except Exception as exc:
            result = {
                "success": False,
                "msg": f"读取账号绑定失败: {exc}",
                "binding": {
                    "qq": identity.qq,
                    "storage_key": identity.storage_key,
                    "launcher_type": identity.launcher_type,
                    "launcher_id": identity.launcher_id,
                    "sender_id": identity.sender_id,
                },
                "account": {},
            }
            ACCOUNT_CONTEXT_CACHE.set(cache_key, result, ttl_seconds=60.0)
            return result

        account = account_wrapper.get("account") if isinstance(account_wrapper, dict) else {}
        if not isinstance(account, dict):
            account = {}

        student_id = _text(account.get("student_id"))
        result = {
            "success": True,
            "binding": {
                "qq": identity.qq,
                "storage_key": identity.storage_key,
                "launcher_type": identity.launcher_type,
                "launcher_id": identity.launcher_id,
                "sender_id": identity.sender_id,
            },
            "account": {
                "student_id": student_id,
                "is_bound": bool(student_id),
                "has_password": bool(account.get("has_password")),
                "library_default_location": _text(account.get("library_default_location")),
                "library_default_seat_no": _text(account.get("library_default_seat_no")),
                "has_seminar_mobile": bool(account.get("has_seminar_mobile")),
                "profile_file": _text(account.get("profile_file"), strip=False),
            },
        }
        ACCOUNT_CONTEXT_CACHE.set(cache_key, result)
        return result

    def get_time_snapshot(self, timezone: str = "Asia/Shanghai") -> dict[str, Any]:
        cache_key = f"server_time:{timezone}"

        cached = SERVER_TIME_CACHE.get(cache_key)
        if cached is not None:
            return cached

        snapshot = mcp_server.get_server_time(timezone=timezone)
        if not isinstance(snapshot, dict):
            result = {
                "success": False,
                "timezone": timezone,
                "msg": "获取服务器时间失败",
            }
        else:
            result = snapshot

        SERVER_TIME_CACHE.set(cache_key, result)
        return result

    def get_runtime_context(
        self,
        session: provider_session.Session,
        identity_hint: dict[str, Any] | None = None,
        timezone: str = "Asia/Shanghai",
    ) -> dict[str, Any]:
        identity = self._resolve_identity(session, identity_hint=identity_hint or {})
        cache_key = f"user:{identity.storage_key}:runtime_context:{timezone}"

        cached = RUNTIME_CONTEXT_CACHE.get(cache_key)
        if cached is not None:
            return cached

        account_context = self.get_sender_account_context(
            session,
            identity_hint=identity_hint,
        )
        server_time = self.get_time_snapshot(timezone=timezone)
        result = {
            "success": bool(account_context.get("success", True) and server_time.get("success", True)),
            "binding": account_context.get("binding") or {},
            "account": account_context.get("account") or {},
            "server_time": server_time,
        }
        RUNTIME_CONTEXT_CACHE.set(cache_key, result)
        return result

    def get_cache_statistics(self) -> dict[str, Any]:
        """Get cache statistics for monitoring."""
        return get_cache_stats()

    def run_tool(
        self,
        tool_name: str,
        params: dict[str, Any],
        session: provider_session.Session,
        query_id: int,
        identity_hint: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        handler = self._tool_dispatch.get(tool_name)
        if handler is None:
            return {"success": False, "msg": f"未知工具: {tool_name}"}

        identity = self._resolve_identity(session, identity_hint=identity_hint or {})
        paths = self._build_storage_paths(identity)

        try:
            _CURRENT_IDENTITY.value = identity
            with self._activate_user_storage(paths):
                result = handler(params or {})
        except Exception as exc:
            return {"success": False, "msg": f"{tool_name} 执行异常: {exc}"}
        finally:
            _CURRENT_IDENTITY.value = None

        # Cache invalidation after successful writes
        if isinstance(result, dict) and result.get("success"):
            effective_tool = _text(result.get("_resolved_tool_name")) or tool_name
            if effective_tool in {"setup_account"}:
                if result.get("binding_changed"):
                    # This file is outside output_dir and tracked by Storage.
                    paths.schedule_file.write_text("{}", encoding="utf-8")
                invalidate_user_cache(identity.storage_key)
            elif effective_tool == "preferences":
                action = (result.get("_effective_params") or params or {}).get("action")
                if action in {"set", "clear"}:
                    invalidate_account_cache(identity.storage_key)
                    LIBRARY_QUERY_CACHE.invalidate_pattern(f"user:{identity.storage_key}:")
            elif effective_tool in {"sync_schedule"}:
                invalidate_schedule_cache(identity.storage_key)
            elif effective_tool in {"library_reserve", "library_auto_signin", "library_cancel"}:
                LIBRARY_QUERY_CACHE.invalidate_pattern(f"user:{identity.storage_key}:")
            elif effective_tool in {"seminar_reserve", "seminar_signin", "seminar_cancel"}:
                SEMINAR_QUERY_CACHE.invalidate_pattern(f"user:{identity.storage_key}:")

        if isinstance(result, dict):
            self._decorate_result(result, tool_name, identity, paths, query_id)
        return result

    def _resolve_identity(
        self,
        session: provider_session.Session,
        identity_hint: dict[str, Any] | None = None,
    ) -> SessionIdentity:
        hint = identity_hint or {}
        sender_id = _clean_session_id(hint.get("sender_id")) or _clean_session_id(session.sender_id)
        launcher_id = _clean_session_id(hint.get("launcher_id")) or _clean_session_id(session.launcher_id)
        qq = sender_id or launcher_id or "unknown"

        storage_key = re.sub(r"[^0-9A-Za-z._-]+", "_", qq).strip("._-")
        if not storage_key:
            storage_key = hashlib.sha1(qq.encode("utf-8")).hexdigest()[:16]

        return SessionIdentity(
            qq=qq,
            storage_key=storage_key,
            launcher_type=session.launcher_type.value,
            launcher_id=launcher_id,
            sender_id=sender_id,
        )

    def _build_storage_paths(self, identity: SessionIdentity) -> UserStoragePaths:
        """Build storage paths from thread-local storage.

        The paths must be set by caller via set_current_user_paths() before
        calling run_tool().
        """
        paths = get_current_user_paths()
        if paths is None:
            raise RuntimeError(
                f"User storage paths not set for {identity.storage_key}. "
                "Call set_current_user_paths() before run_tool()."
            )
        return paths

    def _decorate_result(
        self,
        result: dict[str, Any],
        tool_name: str,
        identity: SessionIdentity,
        paths: UserStoragePaths,
        query_id: int,
    ) -> None:
        effective_tool_name = _text(result.get("_resolved_tool_name")) or tool_name

        if effective_tool_name in {"setup_account", "system_status"}:
            result["session_binding"] = {
                "qq": identity.qq,
                "launcher_type": identity.launcher_type,
                "launcher_id": identity.launcher_id,
                "sender_id": identity.sender_id,
                "query_id": query_id,
            }

        if effective_tool_name == "system_status":
            result["storage"] = {
                "mode": "langbot_storage_api",
                "has_schedule_cache": paths.schedule_file.exists(),
                "has_output_dir": paths.output_dir.exists(),
                "has_shared_period_config": (paths.shared_data_dir / SHARED_PERIOD_TIME_FILE).exists(),
            }

        if effective_tool_name == "seminar_reserve":
            result["auto_signin_mode"] = "manual_scan_only"
            if result.get("success"):
                note = "插件版不会启动后台自动签到线程，请在签到时间前后再次调用 seminar_signin(auto_scan=true) 或 seminar_signin(record_id=...)。"
                result["msg"] = f"{_text(result.get('msg'))}；{note}".strip("；")

    def _henu_cli(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_command = _text(params.get("command"), strip=False)
        spec = inspect_cli_command(raw_command)
        safe_command = redact_cli_command(raw_command)

        if spec.is_help:
            help_payload = build_help_payload(spec.help_topic)
            return {
                "success": True,
                "msg": help_payload["summary"],
                "cli": {
                    "mode": "help",
                    "command": safe_command,
                    "topic": help_payload["topic"],
                },
                "commands": help_payload["commands"],
                "examples": help_payload["examples"],
                "tips": help_payload["tips"],
                "next_commands": build_next_commands(spec),
            }

        if spec.error:
            help_payload = build_help_payload(spec.help_topic)
            return {
                "success": False,
                "msg": spec.error,
                "cli": {
                    "mode": "error",
                    "command": safe_command,
                    "topic": help_payload["topic"],
                },
                "commands": help_payload["commands"],
                "examples": help_payload["examples"],
                "tips": help_payload["tips"],
                "next_commands": build_next_commands(spec),
            }

        if not spec.resolved_tool:
            return {
                "success": False,
                "msg": "命令未解析到具体动作，请先执行 `help`。",
                "cli": {"mode": "error", "command": safe_command},
                "next_commands": ["help"],
            }

        handler = self._tool_dispatch.get(spec.resolved_tool)
        if handler is None or spec.resolved_tool == "henu_cli":
            return {
                "success": False,
                "msg": f"CLI 路由失败：未找到 `{spec.resolved_tool}`。",
                "cli": {"mode": "error", "command": safe_command, "resolved_tool": spec.resolved_tool},
                "next_commands": ["help"],
            }

        return self._cli_result(spec, handler(spec.params), safe_command)

    @staticmethod
    def _cli_result(spec: CliCommandSpec, result: Any, safe_command: str) -> dict[str, Any]:
        if not isinstance(result, dict):
            result = {
                "success": False,
                "msg": f"{spec.resolved_tool} 返回了非字典结果。",
            }

        result.setdefault("cli", {})
        if isinstance(result["cli"], dict):
            result["cli"].update(
                {
                    "mode": "exec",
                    "command": safe_command,
                    "action": spec.action,
                    "resolved_tool": spec.resolved_tool,
                }
            )
        result["_resolved_tool_name"] = spec.resolved_tool
        result["_effective_params"] = redact_cli_params(spec.params)
        result["next_commands"] = build_next_commands(spec, result)
        return result

    @contextlib.contextmanager
    def _activate_user_storage(self, paths: UserStoragePaths):
        """Activate user storage paths for file operations.

        This sets global variables in course_schedule and mcp_server modules
        to point to the user-specific paths.
        Also sets storage_paths base dir for shared cache (data/shared/).
        """
        paths.user_root.mkdir(parents=True, exist_ok=True)
        paths.output_dir.mkdir(parents=True, exist_ok=True)

        # Shared files: persistent data/shared/ under plugin root (NOT per-user temp)
        import campus_core.storage_paths as _sp
        _sp.set_base_dir(self.base_dir)

        shared_dir = paths.shared_data_dir
        shared_dir.mkdir(parents=True, exist_ok=True)
        period_time_file = shared_dir / SHARED_PERIOD_TIME_FILE
        period_calibration_state_file = shared_dir / SHARED_CALIBRATION_FILE
        xiqueer_request_file = shared_dir / SHARED_XIQUEER_FILE

        with _RUNTIME_STATE_LOCK:
            original_state = henu_runtime.snapshot_runtime_paths()
            original_worker = server_impl._ensure_seminar_auto_signin_worker

            try:
                henu_runtime.set_runtime_paths(
                    xk_cookie_file=paths.xk_cookie_file,
                    profile_file=paths.profile_file,
                    output_dir=paths.output_dir,
                    library_cookie_file=paths.library_cookie_file,
                    seminar_signin_task_file=paths.seminar_signin_task_file,
                    hebao_token_file=paths.yunfz_token_file,
                    cas_cookie_file=paths.cas_cookie_file,
                    period_time_file=period_time_file,
                    period_calibration_state_file=period_calibration_state_file,
                    xiqueer_request_file=xiqueer_request_file,
                )
                server_impl._ensure_seminar_auto_signin_worker = self._noop_auto_signin_worker
                yield
            finally:
                henu_runtime.restore_runtime_paths(original_state)
                server_impl._ensure_seminar_auto_signin_worker = original_worker

    @staticmethod
    def _noop_auto_signin_worker() -> None:
        return None

    def _setup_account(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.setup_account(
            student_id=_text(params.get("student_id")),
            password=_text(params.get("password"), strip=False),
            library_location=_text(params.get("library_location")),
            library_seat_no=_text(params.get("library_seat_no")),
            verify_login=_bool(params.get("verify_login"), True),
            calibrate_period_time=_bool(params.get("calibrate_period_time"), True),
        )


    def _preferences(self, params: dict[str, Any]) -> dict[str, Any]:
        action = params.get("action")
        if action == "get":
            return mcp_server.preferences_get()
        if action == "set":
            return mcp_server.preferences_set(
                library_location=params.get("library_location"),
                library_seat_no=params.get("library_seat_no"),
            )
        if action == "clear":
            return mcp_server.preferences_clear(keys=params.get("keys", []))
        return {"success": False, "error_code": "invalid_action", "msg": "不支持的偏好操作"}

    def _smart_course_selection(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.smart_course_selection(
            source_path=_text(params.get("source_path") or params.get("source") or params.get("excel_path") or params.get("excel")),
            excel_path=_text(params.get("excel_path") or params.get("excel")),
            json_path=_text(params.get("json_path") or params.get("json")),
            user_class=_text(params.get("user_class") or params.get("class")),
            sheet_name=_text(params.get("sheet_name") or params.get("sheet")) or "2026-2027-1学期",
            semester=_text(params.get("semester")),
            mode=_text(params.get("mode")) or "plan",
            like_early8=_bool(params.get("like_early8"), False),
            avoid_early8=_bool(params.get("avoid_early8"), False),
            compact_days=_bool(params.get("compact_days"), False),
            target_days=_int(params.get("target_days"), 3),
            avoid_evening=_bool(params.get("avoid_evening"), False),
            allow_unscheduled=_bool(params.get("allow_unscheduled"), True),
            include_common=_bool(params.get("include_common"), True),
            include_course_options=_bool(params.get("include_course_options"), False),
            top_k=_int(params.get("top_k"), 3),
            max_combinations=_int(params.get("max_combinations"), 200000),
        )

    def _smart_course_select(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._smart_course_selection(params)

    def _grade_query(self, params: dict[str, Any]) -> dict[str, Any]:
        from henu_plugin.grades import query_grades
        identity = getattr(_CURRENT_IDENTITY, "value", None)
        if identity is None or identity.launcher_type != "person":
            return {"success": False, "error_code": "private_reply_required", "msg": "个人成绩只能在私聊查询。"}
        profile = server_impl.load_json(server_impl.PROFILE_FILE)
        student_id = str(profile.get("student_id") or "").strip()
        if not student_id:
            return {"success": False, "error_code": "grade_account_required", "msg": "请先在私聊绑定校园账号。"}
        client = server_impl.HenuXkClient(student_id, "", saved_cookies=server_impl._load_xk_cookies())
        return query_grades(client, student_id, view=params["view"], page=params.get("page", 1))

    def _sync_schedule(self, params: dict[str, Any]) -> dict[str, Any]:
        result = mcp_server.sync_schedule(
            xn=_text(params.get("xn")) or None,
            xq=_text(params.get("xq")) or None,
            auto_calibrate=_bool(params.get("auto_calibrate"), True),
        )
        # Invalidate schedule cache after sync
        identity = getattr(_CURRENT_IDENTITY, "value", None)
        if result.get("success") and identity:
            SCHEDULE_CACHE.invalidate_pattern(f"user:{identity.storage_key}:")
            # Save schedule to Storage after successful sync
            paths = get_current_user_paths()
            if paths and paths.output_dir:
                import json
                schedule_files = list(paths.output_dir.glob("schedule_clean_*.json"))
                if schedule_files:
                    latest = max(schedule_files, key=lambda p: p.stat().st_mtime)
                    try:
                        schedule_data = json.loads(latest.read_text(encoding="utf-8"))
                        schedule_data["_subject_student_id"] = str(
                            server_impl._effective_profile().get("student_id") or ""
                        ).strip()
                        paths.schedule_file.write_text(
                            json.dumps(schedule_data, ensure_ascii=False, indent=2),
                            encoding="utf-8"
                        )
                    except Exception:
                        pass
        return result

    def _schedule_query(self, params: dict[str, Any]) -> dict[str, Any]:
        identity = getattr(_CURRENT_IDENTITY, "value", None)
        view = _text(params.get("view")) or "current"
        timezone = _text(params.get("timezone")) or "Asia/Shanghai"
        target_date = _text(params.get("target_date")) or ""

        # Try to restore schedule from Storage if not in output_dir
        paths = get_current_user_paths()
        if paths and paths.output_dir:
            import shutil
            schedule_files = list(paths.output_dir.glob("schedule_clean_*.json"))
            if not schedule_files and paths.schedule_file.exists():
                try:
                    import json
                    schedule_data = json.loads(paths.schedule_file.read_text(encoding="utf-8"))
                    target = paths.output_dir / "schedule_clean_latest.json"
                    target.write_text(
                        json.dumps(schedule_data, ensure_ascii=False, indent=2),
                        encoding="utf-8"
                    )
                except Exception:
                    pass

        # Try cache for read-only views
        if identity and view in {"current", "now", "week", "full"}:
            cache_key = f"user:{identity.storage_key}:schedule:{view}:{target_date}"
            cached = SCHEDULE_CACHE.get(cache_key)
            if cached is not None:
                return cached

        result = mcp_server.schedule_query(
            view=view,
            timezone=timezone,
            target_date=target_date,
            auto_calibrate=_bool(params.get("auto_calibrate"), True),
        )

        # Cache successful read-only queries (permanent TTL)
        if result.get("success") and identity and view in {"current", "now", "week", "full"}:
            SCHEDULE_CACHE.set(cache_key, result, ttl_seconds=315360000.0)  # 10 years

        return result

    def _library_query(self, params: dict[str, Any]) -> dict[str, Any]:
        identity = getattr(_CURRENT_IDENTITY, "value", None)
        view = (_text(params.get("view")) or "current").strip().lower()
        record_type = _text(params.get("record_type")) or "1"
        page = _int(params.get("page"), 1)
        limit = _int(params.get("limit"), 20)
        target_date = _text(params.get("target_date"))
        location = _text(params.get("location"))
        area_id = _text(params.get("area_id"))
        preferred_time = _text(params.get("preferred_time")) or "08:00"
        preferred_end_time = _text(params.get("preferred_end_time"))

        # Try cache for read operations
        if identity:
            cache_key = (
                f"user:{identity.storage_key}:library:{view}:{record_type}:{page}:{limit}:"
                f"{target_date}:{location}:{area_id}:{preferred_time}:{preferred_end_time}"
            )
            cached = LIBRARY_QUERY_CACHE.get(cache_key)
            if cached is not None:
                return cached

        result = mcp_server.library_query(
            view=view,
            record_type=record_type,
            page=page,
            limit=limit,
            target_date=target_date,
            location=location,
            area_id=area_id,
            preferred_time=preferred_time,
            preferred_end_time=preferred_end_time,
        )

        # Cache successful queries
        if result.get("success") and identity:
            ttl_seconds = 20.0 if view == "seats" else None
            LIBRARY_QUERY_CACHE.set(cache_key, result, ttl_seconds=ttl_seconds)

        return result

    def _course_selection_query(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.course_selection_query(
            view=_text(params.get("view")) or "status",
            xktype=_text(params.get("xktype")) or "2",
        )

    def _course_selection_plan(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.course_selection_plan(
            candidates_json=_text(params.get("candidates_json")),
            existing_schedule_json=_text(params.get("existing_schedule_json")),
            preferences_json=_text(params.get("preferences_json")),
            top_k=_int(params.get("top_k"), 10),
        )

    def _course_selection_submit(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.course_selection_submit(
            payload_json=_text(params.get("payload_json")),
        )

    def _course_monitor_config(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.course_monitor_config(
            config_json=_text(params.get("config_json")),
            merge=bool(params.get("merge", True)),
        )

    def _course_monitor_once(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.course_monitor_once(
            config_json=_text(params.get("config_json")),
            send_notifications=bool(params.get("send_notifications", True)),
        )

    def _course_monitor_run(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.course_monitor_run(
            config_json=_text(params.get("config_json")),
            max_checks=_int(params.get("max_checks"), 1),
            duration_seconds=_int(params.get("duration_seconds"), 0),
            send_notifications=bool(params.get("send_notifications", True)),
        )

    def _course_monitor_notify_test(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.course_monitor_notify_test(
            config_json=_text(params.get("config_json")),
        )

    def _library_reserve(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.library_reserve(
            location=_text(params.get("location")),
            seat_no=_text(params.get("seat_no")),
            target_date=_text(params.get("target_date")),
            preferred_time=_text(params.get("preferred_time")),
            preferred_end_time=_text(params.get("preferred_end_time")),
            end_policy=_text(params.get("end_policy")),
            retry_until=_text(params.get("retry_until")),
            retry_interval_seconds=_int(params.get("retry_interval_seconds"), 2),
            max_attempts=_int(params.get("max_attempts"), 1),
        )

    def _library_auto_signin(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.library_auto_signin(
            record_id=_text(params.get("record_id")),
        )

    def _library_cancel(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.library_cancel(
            record_id=_text(params.get("record_id")),
            record_type=_text(params.get("record_type")) or "auto",
        )

    def _seminar_group(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.seminar_group(
            action=_text(params.get("action")) or "list",
            group_name=_text(params.get("group_name")),
            member_ids=_text(params.get("member_ids")),
            note=_text(params.get("note")),
        )

    def _seminar_query(self, params: dict[str, Any]) -> dict[str, Any]:
        identity = getattr(_CURRENT_IDENTITY, "value", None)
        view = _text(params.get("view")) or "rooms"
        target_date = _text(params.get("target_date")) or ""
        page = _int(params.get("page"), 1)

        # Try cache for read operations
        if identity and view in {"rooms", "filters", "detail"}:
            cache_key = f"user:{identity.storage_key}:seminar:{view}:{target_date}:{page}"
            cached = SEMINAR_QUERY_CACHE.get(cache_key)
            if cached is not None:
                return cached

        result = mcp_server.seminar_query(
            view=view,
            target_date=target_date,
            members=_int(params.get("members"), 0),
            name=_text(params.get("name")),
            room=_text(params.get("room")),
            start_time=_text(params.get("start_time")),
            end_time=_text(params.get("end_time")),
            library_ids=_text(params.get("library_ids")),
            library_names=_text(params.get("library_names")),
            floor_ids=_text(params.get("floor_ids")),
            floor_names=_text(params.get("floor_names")),
            category_ids=_text(params.get("category_ids")),
            category_names=_text(params.get("category_names")),
            boutique_ids=_text(params.get("boutique_ids")),
            boutique_names=_text(params.get("boutique_names")),
            page=page,
            area_id=_text(params.get("area_id")),
            record_type=_text(params.get("record_type")) or "1",
            limit=_int(params.get("limit"), 20),
            mode=_text(params.get("mode")) or "books",
            status=_text(params.get("status")),
        )

        # Cache successful queries
        if result.get("success") and identity and view in {"rooms", "filters", "detail"}:
            SEMINAR_QUERY_CACHE.set(cache_key, result)

        return result

    def _seminar_reserve(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.seminar_reserve(
            area_id=_text(params.get("area_id")),
            target_date=_text(params.get("target_date")),
            start_time=_text(params.get("start_time")),
            end_time=_text(params.get("end_time")),
            end_date=_text(params.get("end_date")),
            title=_text(params.get("title")),
            title_id=_text(params.get("title_id")),
            content=_text(params.get("content")),
            mobile=_text(params.get("mobile")),
            group_name=_text(params.get("group_name")),
            member_ids=_text(params.get("member_ids")),
            is_open=_int(params.get("is_open"), 0),
            cate_id=_text(params.get("cate_id")),
            time_ranges_json=_text(params.get("time_ranges_json")),
        )

    def _seminar_signin(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.seminar_signin(
            record_id=_text(params.get("record_id")),
            auto_scan=_bool(params.get("auto_scan"), False),
        )

    def _seminar_cancel(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.seminar_cancel(
            record_id=_text(params.get("record_id")),
        )

    def _set_calibration_source(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.set_calibration_source(
            data=_text(params.get("data"), strip=False),
            cookie=_text(params.get("cookie"), strip=False),
            user_agent=_text(params.get("user_agent"), strip=False)
            or "KingoPalm/2.6.449 (iPhone; iOS 26.3; Scale/3.00)",
        )

    def _system_status(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.system_status(
            timezone=_text(params.get("timezone")) or "Asia/Shanghai",
        )

    def _yunfz_leave_query(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.yunfz_leave_query(
            view=_text(params.get("view")) or "list",
            leave_id=_text(params.get("leave_id")),
            page=_int(params.get("page"), 1),
            page_size=_int(params.get("page_size"), 20),
        )

    def _yunfz_signin_query(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.yunfz_signin_query(
            view=_text(params.get("view")) or "list",
            page=_int(params.get("page"), 1),
            page_size=_int(params.get("page_size"), 20),
        )

    def _yunfz_checksleep_query(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.yunfz_checksleep_query(
            view=_text(params.get("view")) or "list",
            page=_int(params.get("page"), 1),
            page_size=_int(params.get("page_size"), 20),
        )

    def _yunfz_activity_query(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.yunfz_activity_query(
            view=_text(params.get("view")) or "list",
            page=_int(params.get("page"), 1),
            page_size=_int(params.get("page_size"), 20),
        )

    def _yunfz_collection_query(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.yunfz_collection_query(
            view=_text(params.get("view")) or "list",
            page=_int(params.get("page"), 1),
            page_size=_int(params.get("page_size"), 20),
        )

    def _empty_classroom_query(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.empty_classroom_query(
            view=_text(params.get("view")) or "free",
            term_code=_text(params.get("term_code")),
            week=_int(params.get("week"), 0),
            day_of_week=_int(params.get("day_of_week"), 0),
            period=_int(params.get("period"), 0),
            campus_code=_text(params.get("campus_code")),
            building_code=_text(params.get("building_code")),
            campus_text=_text(params.get("campus_text")),
            building_text=_text(params.get("building_text")),
            classroom_text=_text(params.get("classroom_text")),
            type_code=_text(params.get("type_code")),
            min_capacity=_int(params.get("min_capacity"), 0),
            keyword=_text(params.get("keyword")),
            room_id=_text(params.get("room_id")),
            freshness=_text(params.get("freshness")) or "cache_first",
            force_refresh=_bool(params.get("force_refresh"), False),
            ttl_seconds=_int(params.get("ttl_seconds"), 300),
            max_stale_seconds=_int(params.get("max_stale_seconds"), 86400),
        )

    def _empty_classroom_sync(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.empty_classroom_sync(
            term_code=_text(params.get("term_code")),
            campus_code=_text(params.get("campus_code")),
            building_code=_text(params.get("building_code")),
            type_code=_text(params.get("type_code")),
            force_refresh=_bool(params.get("force_refresh"), False),
        )

    def _resource_registry_query(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.resource_registry_query(
            view=_text(params.get("view")) or "search",
            query=_text(params.get("query")),
            resource_type=_text(params.get("resource_type")),
            campus_code=_text(params.get("campus_code")),
            building_code=_text(params.get("building_code")),
            limit=_int(params.get("limit"), 20),
        )

    def _resource_registry_sync(self, params: dict[str, Any]) -> dict[str, Any]:
        return mcp_server.resource_registry_sync(
            scope=_text(params.get("scope")) or "all",
            force_refresh=_bool(params.get("force_refresh"), False),
        )

    async def run_electricity_cli(self, spec: CliCommandSpec, session: provider_session.Session,
                                  identity_hint: dict[str, Any], *,
                                  address: electricity_client.MeterAddress | None = None) -> dict[str, Any]:
        identity = self._resolve_identity(session, identity_hint)
        if identity.launcher_type != "person":
            return {"success": False, "error_code": "private_reply_required", "msg": "请在私聊中查询电量。"}
        if not _ELECTRICITY_SLOT.acquire(blocking=False):
            return {"success": False, "error_code": "electricity_busy", "msg": "电费查询正忙，请稍后再试。"}

        deadline = time.monotonic() + _ELECTRICITY_QUERY_SECONDS
        try:
            future = _ELECTRICITY_WORKER.submit(
                self._electricity_query, spec.params, deadline=deadline, openid=identity.qq, address=address,
            )
        except RuntimeError:
            _ELECTRICITY_SLOT.release()
            return {"success": False, "msg": "电费服务暂不可用，请稍后再试。"}
        # 等工作线程实际退出才放行下一笔，不能由 QQ 等待超时触发放行。
        future.add_done_callback(lambda _: _ELECTRICITY_SLOT.release())
        try:
            result = await asyncio.wait_for(asyncio.wrap_future(future), max(0, deadline - time.monotonic()))
        except TimeoutError:
            result = {"success": False, "error_code": "electricity_timeout", "msg": "电费查询超时，请稍后再试。"}
        except Exception:
            result = {"success": False, "msg": "电费查询暂时失败，请稍后再试。"}
        return self._cli_result(spec, result, redact_cli_command(spec.raw))

    def _electricity_query(self, params: dict[str, Any], *, deadline: float | None = None,
                           openid: str = "", address: electricity_client.MeterAddress | None = None) -> dict[str, Any]:
        path = _electricity_context_path()
        if path is None:
            return {"success": False, "msg": "电费查询未配置，需要管理员设置 HENU_ELECTRICITY_CONTEXT。"}
        openid = openid or self._current_openid()
        if openid and _ELECTRICITY_COOLDOWN.get(openid):
            return {"success": False, "msg": "查询太快，请 10 秒后再试。"}
        try:
            outcomes = electricity_client.query_saved(path, address or _text(params.get("text")), deadline=deadline)
        except electricity_client.ElectricityLookupError as exc:
            lines = [str(exc)]
            lines.extend(f"电费 {candidate.command_text}" for candidate in exc.candidates)
            if exc.candidates:
                lines.append("复制一条电费命令重查。")
            return {
                "success": False, "msg": str(exc), "reply_text": "\n".join(lines),
                "candidates": [{"campus": item.campus, "building": item.building, "room": item.room,
                                "floor": item.floor, "meter": item.meter, "command_text": item.command_text}
                               for item in exc.candidates],
            }
        except electricity_client.ElectricityAuthError:
            return {"success": False, "msg": "电费查询的登录态已失效，请联系管理员重新导入。"}
        except electricity_client.ElectricityError as exc:
            return {"success": False, "msg": str(exc)}
        first = outcomes[0]
        floor = _text(first.get("floor"))
        if floor.lstrip("+-").isdigit():
            floor = f"{floor}层"
        location = (first["campus"], first["building"], floor, f"{first['room']}室")
        lines = [" ".join(part for part in location if part)]
        for item in outcomes:
            if item["meter"] == "unknown":
                reading = f"剩余 {item['quantity']} {item['unit'] or ''}".rstrip()
                lines.append(f"{reading}（表型待确认）")
                continue
            kind = "空调" if item["meter"] == "aircon" else "照明"
            lines.append(f"{kind}：{item['error']}" if "error" in item
                         else f"{kind}：剩余 {item['quantity']} {item['unit'] or ''}".rstrip())
        success = any("error" not in item for item in outcomes)
        if success and openid:
            _ELECTRICITY_COOLDOWN.set(openid, True)
        return {"success": success, "reply_text": "\n".join(lines)}

    def _yuketang_config_path(self) -> Path:
        paths = get_current_user_paths()
        if paths is None or not getattr(paths, "yuketang_config_file", None):
            raise RuntimeError("User storage paths not set for yuketang config.")
        return paths.yuketang_config_file

    def _current_openid(self) -> str:
        identity = getattr(_CURRENT_IDENTITY, "value", None)
        return (identity.qq if identity else "") or ""

    def _bridge_push(self, config: dict[str, Any]) -> dict[str, Any]:
        """配置写成功后的尽力推送。桥不可达不影响本地成功语义。"""
        try:
            if bridge_client.bridge_settings() is None:
                return {"status": "disabled"}
            openid = self._current_openid()
            if not openid:
                return {"status": "no_identity"}
            result = bridge_client.push_config(
                openid, yuketang_config.sanitize_config(config)
            )
            if result.get("ok"):
                return {"status": "ok", "hash": _text(result.get("hash"))}
            return {"status": "rejected", "detail": _text(result.get("msg"))}
        except bridge_client.BridgeError as exc:
            return {"status": "unreachable", "detail": str(exc)}

    def _bridge_merge_status(self, result: dict[str, Any]) -> dict[str, Any]:
        """status 查询时合并守护进程实时状态；哈希不一致顺手重推自愈。"""
        result["bridge"] = {"status": "unverified", "monitoring_state": "unverified",
                            "exam_submission_state": "not_checked"}
        try:
            if bridge_client.bridge_settings() is None:
                return result
            openid = self._current_openid()
            if not openid:
                return result
            live = bridge_client.fetch_status(openid)
            if not live.get("ok"):
                return result

            notes: list[str] = []
            cookie = live.get("cookie") if isinstance(live.get("cookie"), dict) else None
            if cookie:
                who = _text(cookie.get("username")) or openid[-6:]
                expires = _text(cookie.get("expires_at"))
                notes.append(
                    f"登录状态：已登录（{who}，有效期至 {expires or '未知'}）"
                    if expires else f"登录状态：已登录（{who}，有效期未知）"
                )
            else:
                notes.append("登录状态：未登录（请私聊执行 yuketang login，使用已保存的雨课堂账号密码）")

            local_config = yuketang_config.load_config(self._yuketang_config_path())
            local_hash = bridge_client.canonical_hash(
                yuketang_config.sanitize_config(local_config)
            )
            config_matches = live.get("config_present") is True and _text(live.get("config_hash")) == local_hash
            if not config_matches:
                result['_yuketang_sync_required'] = True
                result['_yuketang_openid'] = openid
                notes.append("桥端配置缺失或不同，将在本地持久化完成后同步。")

            uptime = _int(live.get("uptime_s"), 0)
            wired = live.get('daemon_wired') is True
            daemon = live.get("daemon") if isinstance(live.get("daemon"), dict) else {}
            identities = daemon.get("openids")
            identities_valid = isinstance(identities, list) and all(isinstance(item, str) for item in identities)
            registered = openid in identities if identities_valid else None
            age = daemon.get("age_s")
            age_valid = isinstance(age, (int, float)) and not isinstance(age, bool)
            fresh = 0 <= age <= 75 if age_valid else None
            monitoring_state = "unverified"
            if wired and config_matches and fresh is True and identities_valid:
                if registered is local_config["enabled"]:
                    monitoring_state = "running" if registered else "stopped"
            notes.append(f"桥服务：已连接（在线 {uptime} 秒）")
            notes.append("任务执行器：已接入" if wired else "任务执行器：桥端报告尚未接入，不能确认自动化会执行。")
            notes.append({"running": "监听注册：当前身份已注册，配置一致且心跳有效。",
                          "stopped": "监听注册：当前身份已移除，已确认监听注册停用。",
                          "unverified": "监听注册：无法确认；请核对配置同步、身份注册及执行器心跳。"}[monitoring_state])
            notes.append("考试作答与交卷：本次状态查询未核验；答案保存不等于正式交卷。")
            result["bridge"].update({"status": "ok", "uptime_s": uptime, "daemon_wired": wired,
                                    "config_hash_matches": config_matches, "identity_registered": registered,
                                    "heartbeat_fresh": fresh, "monitoring_state": monitoring_state})

            lines = _text(result.get("reply_text"), strip=False).split("\n")
            merged = [notes.pop(0) if line.startswith("登录状态：") else line for line in lines]
            merged = ["桥服务：已连接" if line.startswith("守护进程：") else line for line in merged]
            for note in notes:
                merged.append(note)
            result["reply_text"] = "\n".join(merged)
        except bridge_client.BridgeError:
            lines = _text(result.get("reply_text"), strip=False).split("\n")
            result["reply_text"] = "\n".join(
                "守护进程：不可达（无法确认远端运行状态，下次查询将重试）"
                if line.startswith("守护进程：") else line
                for line in lines
            )
            result["bridge"]["status"] = "unreachable"
            result['_yuketang_sync_required'] = True
            result['_yuketang_openid'] = self._current_openid()
        except Exception:
            pass
        return result

    def _yuketang_read(self) -> dict[str, Any]:
        return yuketang_config.load_config(self._yuketang_config_path())

    def _yuketang_apply(
        self, applier: Callable[[dict[str, Any]], dict[str, Any]]
    ) -> dict[str, Any]:
        config_file = self._yuketang_config_path()
        config = yuketang_config.load_config(config_file)
        result = applier(config)
        if isinstance(result, dict) and result.get("success"):
            yuketang_config.save_config(config_file, config)
            result['_yuketang_sync_required'] = True
            result['_yuketang_openid'] = self._current_openid()
        return result

    def _yuketang_status(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._bridge_merge_status(
            yuketang_config.build_status_result(self._yuketang_read())
        )

    def _yuketang_config_show(self, params: dict[str, Any]) -> dict[str, Any]:
        return yuketang_config.build_config_show_result(
            self._yuketang_read(), _text(params.get("topic"))
        )

    def _yuketang_set_enabled(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._yuketang_apply(
            lambda config: yuketang_config.apply_enabled(config, params.get("enabled"))
        )

    def _yuketang_domain_set(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._yuketang_apply(
            lambda config: yuketang_config.apply_domain(config, params.get("domain"))
        )

    def _yuketang_lesson_set(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._yuketang_apply(
            lambda config: yuketang_config.apply_lesson_set(config, params)
        )

    def _yuketang_exam_set(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._yuketang_apply(
            lambda config: yuketang_config.apply_exam_set(config, params)
        )

    def _yuketang_list_update(self, params: dict[str, Any]) -> dict[str, Any]:
        if params.get("scope") == "exam_whitelist" and params.get("op") == "add":
            try:
                catalog = self._yuketang_catalog()
                courses = catalog.courses()
                items = params.get("items")
                if not isinstance(items, list) or not items or any(not isinstance(item, str) for item in items):
                    raise CatalogError("rain_course_invalid", "请提供课程名或班级标签。")
                resolved = [resolve_classroom(courses, item) for item in items]
            except CatalogError as exc:
                return self._yuketang_catalog_failure(exc)
            result = self._yuketang_apply(lambda config: yuketang_config.apply_list_update(
                config, "exam_whitelist", "add", [course["classroom_label"] for course in resolved]))
            if result.get("success"):
                result["resolved_classrooms"] = resolved
                result["reply_text"] += "\n已核验课程与班级：" + "；".join(
                    f"{course['course_name']} → {course['classroom_label']}" for course in resolved)
            return result
        return self._yuketang_apply(
            lambda config: yuketang_config.apply_list_update(
                config,
                _text(params.get("scope")),
                _text(params.get("op")),
                params.get("items") or [],
            )
        )

    def _yuketang_catalog(self) -> RainCatalog:
        try:
            live = bridge_client.fetch_status(self._current_openid(), timeout=8)
        except bridge_client.BridgeError:
            raise CatalogError("rain_bridge_unavailable", "雨课堂桥不可达，未修改配置；请稍后重试。") from None
        cookie = live.get("cookie") if isinstance(live.get("cookie"), dict) else {}
        value = cookie.get("cookie")
        if live.get("ok") is not True or not isinstance(value, str) or not value:
            raise CatalogError("rain_login_required", "请先私聊登录雨课堂，再查询课程或新增考试白名单。")
        return RainCatalog(self._yuketang_read()["domain"], value)

    @staticmethod
    def _yuketang_catalog_failure(exc: CatalogError) -> dict[str, Any]:
        return {"success": False, "error_code": exc.code, "msg": str(exc), "reply_text": str(exc)}

    def _yuketang_courses(self, params: dict[str, Any]) -> dict[str, Any]:
        try:
            catalog = self._yuketang_catalog()
            courses = catalog.courses()
        except CatalogError as exc:
            return self._yuketang_catalog_failure(exc)
        lines = [f"本次雨课堂接口返回 {len(courses)} 个课程班级。"]
        lines.extend(f"{course['course_name']} → {course['classroom_label']}（ID {course['classroom_id']}）" for course in courses)
        lines.append('考试白名单新增可用课程名或班级标签；后台保存班级标签，含空格需加引号。')
        coverage = {'total': len(courses), 'scanned': len(courses), 'failed': [], **catalog.course_coverage}
        if not coverage['complete']:
            lines.append('官方未提供穷尽标记，不能据此确认已覆盖所有课程。')
        return {"success": True, "courses": courses, "total": len(courses), "source": "live_rain_api", "coverage": coverage,
                "msg": "雨课堂课程查询成功", "reply_text": "\n".join(lines)}

    def _yuketang_exam_list(self, params: dict[str, Any]) -> dict[str, Any]:
        try:
            catalog = self._yuketang_catalog()
            classroom = resolve_classroom(catalog.courses(), _text(params.get("course")))
            exams = catalog.exams(classroom)
        except CatalogError as exc:
            return self._yuketang_catalog_failure(exc)
        lines = [f"{classroom['course_name']} / {classroom['classroom_label']}：本次查询返回 {len(exams)} 项测验／考试。"]
        for exam in exams:
            line = f"{'测验' if exam['assessment_type'] == 'quiz' else '考试'} · {exam['title']}：{exam['status_label']}；截止 {exam.get('deadline_china', '未提供')}"
            if exam.get("cover_association_verified") is False:
                line += "；封面关联未核实，时间来自活动列表"
            lines.append(line)
        lines.append("以上为只读查询；未开始考试、获取试卷或提交答案。")
        coverage = {'total': 1, 'scanned': 1, 'failed': [], **catalog.activity_coverage.get(classroom['classroom_id'], {})}
        return {"success": True, "classroom": classroom, "exams": exams, "total": len(exams), "coverage": coverage,
                "source": "live_rain_api", "msg": "雨课堂考试查询成功", "reply_text": "\n".join(lines)}

    def _yuketang_browse(self, params: dict[str, Any]) -> dict[str, Any]:
        identity = getattr(_CURRENT_IDENTITY, 'value', None)
        if identity is None or identity.launcher_type != 'person':
            return {'success': False, 'error_code': 'private_reply_required', 'msg': '个人测评只能在本人私聊中查询。'}
        try:
            return self._yuketang_catalog().browse(course=_text(params.get("course")),
                page=int(params.get("page") or 1), view=_text(params.get("view")) or "available", query=_text(params.get('query')))
        except CatalogError as exc:
            return self._yuketang_catalog_failure(exc)

    def _yuketang_activity_show(self, params: dict[str, Any]) -> dict[str, Any]:
        identity = getattr(_CURRENT_IDENTITY, 'value', None)
        if identity is None or identity.launcher_type != 'person':
            return {'success': False, 'error_code': 'private_reply_required', 'msg': '个人测评只能在本人私聊中查询。'}
        try:
            return self._yuketang_catalog().activity_detail(_text(params.get("classroom_id")),
                _text(params.get("type")), _text(params.get("id")))
        except (CatalogError, QuizError) as exc:
            return self._yuketang_catalog_failure(exc)

    def _yuketang_quiz(self, params: dict[str, Any]) -> dict[str, Any]:
        identity = getattr(_CURRENT_IDENTITY, "value", None)
        if identity is None or identity.launcher_type != "person":
            return {"success": False, "error_code": "private_reply_required", "msg": "个人测验只能在私聊中操作。"}
        client = None
        try:
            catalog = self._yuketang_catalog()
            classroom = resolve_classroom(catalog.courses(), _text(params.get("course")),
                                          classroom_id=_text(params.get("classroom_id")))
            activities = catalog.exams(classroom, quizzes_only=True)
            matches = [activity for activity in activities if activity.get("quiz_id") == _text(params.get("quiz_id"))]
            if len(matches) != 1:
                raise QuizError("quiz_target_invalid", "没有找到该班级中唯一匹配的测验；不能使用考试编号代替。")
            client = RainQuiz(catalog.domain, catalog._headers["Cookie"], classroom, matches[0])
            operation = params["operation"]
            if params.get("preview"):
                return client.prepare(operation, _text(params.get("revision")), _text(params.get("answers_json")))
            if operation in {"start", "save", "submit"}:
                revision = _text(params.get("revision"))
                if QUIZ_WRITE_AUTH.get() != (identity.storage_key, operation, params["quiz_id"], revision):
                    raise QuizError("confirmation_required", "测验写入需要本人下一条私聊确认。")
                live = bridge_client.fetch_status(identity.storage_key, timeout=8)
                caps = live.get("capabilities") if isinstance(live.get("capabilities"), dict) else {}
                direct_lease_id = ""
                if live.get("ok") is True and caps.get("leases") is True:
                    lease = bridge_client.lease_acquire(
                        identity.storage_key,
                        classroom["classroom_id"],
                        "quiz",
                        _text(params.get("quiz_id")),
                        owner="plugin-direct-cli",
                        mode="direct",
                        ttl_s=180.0,
                        timeout=8,
                    )
                    if not lease.get("ok"):
                        raise QuizError("quiz_executor_conflict", "当前测验正在被后台接管或存在其他写入租约，请稍后再试。")
                    direct_lease_id = _text((lease.get("lease") or {}).get("lease_id"))
                else:
                    daemon = live.get("daemon")
                    registrations = daemon.get("openids") if isinstance(daemon, dict) else None
                    age = daemon.get("age_s") if isinstance(daemon, dict) else None
                    local_config = self._yuketang_read()
                    config_hash = bridge_client.canonical_hash(yuketang_config.sanitize_config(local_config))
                    if (live.get("ok") is not True or live.get("daemon_wired") is not True
                            or not isinstance(registrations, list) or any(not isinstance(item, str) for item in registrations)
                            or identity.storage_key in registrations or type(age) not in {int, float} or not 0 <= age <= 75
                            or local_config["enabled"] is not False or live.get("config_present") is not True
                            or live.get("config_hash") != config_hash):
                        raise QuizError("quiz_executor_conflict", "请先关闭当前身份的雨课堂监听并核对停止，再直接操作测验。")
                try:
                    if operation == "start":
                        return client.start(revision)
                    if operation == "save":
                        return client.save(revision, _text(params.get("answers_json")))
                    return client.submit(revision)
                finally:
                    if direct_lease_id:
                        try:
                            bridge_client.lease_release(identity.storage_key, direct_lease_id, timeout=5)
                        except Exception:
                            pass
            if params["operation"] == "question":
                return client.question(int(params["index"]))
            if operation == "result":
                return client.result(int(params["index"]) if params.get("index") else None)
            return client.show()
        except CatalogError as exc:
            return {**self._yuketang_catalog_failure(exc),
                    "external_attempted": bool(client and client.attempted),
                    "external_committed": bool(client and client.committed), "retry_safe": not bool(client and client.attempted)}
        except Exception:
            return {"success": False, "error_code": "quiz_operation_failed", "msg": "测验操作结果无法核对，请先查询状态。",
                    "external_attempted": bool(client and client.attempted),
                    "external_committed": bool(client and client.committed), "retry_safe": not bool(client and client.attempted)}

    def _yuketang_start_time(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._yuketang_apply(
            lambda config: yuketang_config.apply_start_time(
                config,
                _text(params.get("op")),
                params.get("course"),
                params.get("slots"),
            )
        )

    def _yuketang_set_token(self, params: dict[str, Any]) -> dict[str, Any]:
        token = params.get("x_access_token")
        return self._yuketang_apply(
            lambda config: yuketang_config.apply_token(config, token)
        )

    def _yuketang_account_set(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._yuketang_apply(
            lambda config: yuketang_config.apply_account_set(
                config, params.get("account"), params.get("password")
            )
        )

    def _yuketang_login(self, params: dict[str, Any]) -> dict[str, Any]:
        """仅启动登录。监听器在 Storage 事务结束后异步等待结果。"""
        openid = self._current_openid()
        config = yuketang_config.load_config(self._yuketang_config_path())
        account = _text(config.get("credentials", {}).get("account"))
        password = str(config.get("credentials", {}).get("password") or "")
        if not account or not password:
            return {
                "success": False,
                "msg": "未绑定雨课堂账号",
                "error_code": "account_unbound",
                "reply_text": "尚未绑定雨课堂账号。请先在雨课堂设置密码，使用雨课堂绑定手机号和该密码（不是学校 IDS 密码）。然后私聊发送：yuketang account set --account <手机号> --password '<密码>'，按提示确认后开始验证。尖括号仅为占位说明，请勿原样填写。",
            }
        force = bool(params.get("force"))
        if not force:
            try:
                live = bridge_client.fetch_status(openid)
                cookie = live.get("cookie") if isinstance(live.get("cookie"), dict) else None
                expires_ms = _int((cookie or {}).get("expires_ms"), 0)
                if live.get("ok") and cookie and expires_ms > int(time.time() * 1000) + 3600_000:
                    who = _text(cookie.get("username")) or "已登录"
                    expires = _text(cookie.get("expires_at"))
                    return {
                        "success": True,
                        "msg": "雨课堂已登录，未重新登录",
                        "reply_text": (
                            f"当前已登录：{who}，cookie 有效期至 {expires or '未知'}；本次未重复登录。\n"
                            "如需强制重新登录（例如换了密码）：yuketang login --force"
                        ),
                    }
            except bridge_client.BridgeError:
                pass  # 桥不可达时照旧走登录流程，由登录请求报错
        try:
            started = bridge_client.login_password(openid, account, password)
        except bridge_client.BridgeError as exc:
            return {
                "success": False,
                "msg": f"桥不可达: {exc}",
                "reply_text": "守护进程桥不可达，稍后再试 `yuketang login`（配置不受影响）。",
            }
        if not started.get("ok"):
            return {"success": False, "error_code": "bridge_login_rejected", "msg": "桥端未接受登录请求",
                    "reply_text": "桥端未接受登录请求，请稍后查询状态。"}
        session_id = _text(started.get("session_id"))
        if not session_id:
            return {'success': False, 'msg': '桥端未返回有效登录会话。'}
        return {'success': True, 'login_session_id': session_id, 'listening_enabled': bool(config.get('enabled')),
                'msg': '雨课堂登录已启动，尚未验证成功。'}

    def _yuketang_logout(self, params: dict[str, Any]) -> dict[str, Any]:
        """Persist stop first; the transaction owner contacts the bridge later."""
        result = self._yuketang_apply(yuketang_config.apply_logout)
        if result.get('success'):
            result['_yuketang_logout_required'] = True
            result['_yuketang_logout_uncertain'] = bool(params.get('login_inflight_unknown'))
            result['reply_text'] = '本地监听已停用，正在请求桥端清除登录态；绑定账号与配置保留。'
        return result


def _run_in_user_storage(storage_paths: UserStoragePaths, func: Callable[..., Any], *args: Any) -> Any:
    base_dir = Path(__file__).resolve().parents[1]
    service = HenuPluginService(base_dir)
    with service._activate_user_storage(storage_paths):
        return func(*args)
