"""Thread-safe durable state store for the self-hosted Rain Classroom bridge.

Stores per-openid configs, cookies, exclusive execution leases, and durable
auto-takeover task receipts. Never logs credentials or cookie values.
"""
from __future__ import annotations

import json
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

from yuketang_bridge.config_adapter import build_upstream_config, redact_extras
from yuketang_bridge.protocol import canonical_hash

DEFAULT_LEASE_TTL = 180.0
MAX_LEASE_TTL = 3600.0
TASK_TERMINAL_STATES = {"saved", "submitted", "failed", "cancelled"}
TASK_VALID_STATES = {"queued", "running", "saved", "submitted", "failed", "cancelled"}


def _lease_key(openid: str, classroom_id: str, assessment_type: str, assessment_id: str) -> str:
    return f"{openid}|{assessment_type}|{classroom_id}|{assessment_id}"


def _now() -> float:
    return time.time()


class BridgeState:
    def __init__(
        self,
        state_dir: Path,
        *,
        daemon_dir: Path | None = None,
        daemon_wired: bool = True,
        on_change: Callable[[], None] | None = None,
        status_provider: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.state_dir / "state.json"
        self.extras_file = self.state_dir / "upstream_extras.json"
        self.daemon_dir = Path(daemon_dir) if daemon_dir else None
        self.daemon_wired = daemon_wired
        self._on_change = on_change
        self._status_provider = status_provider
        self.started_at = _now()
        self._heartbeat_at = _now()
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {
            "configs": {},
            "config_hashes": {},
            "cookies": {},
            "login_sessions": {},
            "leases": {},
            "tasks": {},
        }
        self._load()

    def set_hooks(
        self,
        *,
        on_change: Callable[[], None] | None = None,
        status_provider: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self._on_change = on_change
        self._status_provider = status_provider

    def _notify(self) -> None:
        cb = self._on_change
        if callable(cb):
            try:
                cb()
            except Exception:
                pass

    def _load(self) -> None:
        if not self.state_file.exists():
            return
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for section in self._data:
                    if isinstance(raw.get(section), dict):
                        self._data[section] = raw[section]
        except Exception:
            pass

    def _save(self) -> None:
        fd, tmp = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=str(self.state_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._data, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.state_file)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def get_extras(self) -> dict[str, Any]:
        if not self.extras_file.exists():
            return {}
        try:
            raw = json.loads(self.extras_file.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def set_extras(self, extras: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(extras, dict):
            return {"ok": False, "error_code": "invalid_extras", "msg": "extras 必须是 JSON 对象"}
        with self._lock:
            current = self.get_extras()
            merged = dict(current)
            for key in ("features", "send", "llm", "util"):
                if isinstance(extras.get(key), dict):
                    merged[key] = extras[key]
            fd, tmp = tempfile.mkstemp(prefix=".extras-", suffix=".tmp", dir=str(self.state_dir))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(merged, handle, ensure_ascii=False, indent=2)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.extras_file)
            finally:
                if os.path.exists(tmp):
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
            self._export_upstream_config()
        self._notify()
        return {"ok": True, "extras": redact_extras(merged)}

    def _export_upstream_config(self) -> None:
        if not self.daemon_dir:
            return
        self.daemon_dir.mkdir(parents=True, exist_ok=True)
        target = self.daemon_dir / "config.json"
        upstream = build_upstream_config(self._data["configs"], extras=self.get_extras())
        fd, tmp = tempfile.mkstemp(prefix=".cfg-", suffix=".tmp", dir=str(self.daemon_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(upstream, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, target)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def export_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "configs": json.loads(json.dumps(self._data["configs"])),
                "cookies": json.loads(json.dumps(self._data["cookies"])),
                "extras": self.get_extras(),
            }

    def get_domain(self, openid: str) -> str:
        with self._lock:
            cfg = self._data["configs"].get(openid)
            if isinstance(cfg, dict) and cfg.get("domain"):
                return str(cfg["domain"])
            cookie = self._data["cookies"].get(openid)
            if isinstance(cookie, dict) and cookie.get("domain"):
                return str(cookie["domain"])
            return "www.yuketang.cn"

    def set_cookie(self, openid: str, cookie_info: dict[str, Any]) -> None:
        if not openid or not isinstance(cookie_info, dict):
            return
        with self._lock:
            self._data["cookies"][openid] = dict(cookie_info)
            self._heartbeat_at = _now()
            self._save()
        self._notify()

    def get_cookie(self, openid: str) -> dict[str, Any] | None:
        with self._lock:
            value = self._data["cookies"].get(openid)
            return dict(value) if isinstance(value, dict) else None

    def _prune_expired_leases(self, now: float) -> bool:
        removed = False
        for key, lease in list(self._data["leases"].items()):
            expires_at = lease.get("expires_at", 0)
            if not isinstance(expires_at, (int, float)) or expires_at <= now:
                del self._data["leases"][key]
                removed = True
        return removed

    def heartbeat(self) -> float:
        with self._lock:
            self._heartbeat_at = _now()
            return self._heartbeat_at

    def push_config(self, openid: str, config: dict[str, Any], claimed_hash: str | None = None) -> dict[str, Any]:
        if not openid or not isinstance(config, dict):
            return {"ok": False, "msg": "invalid openid or config"}
        digest = canonical_hash(config)
        if claimed_hash and claimed_hash != digest:
            return {"ok": False, "msg": "config hash mismatch"}
        with self._lock:
            self._data["configs"][openid] = config
            self._data["config_hashes"][openid] = digest
            self._heartbeat_at = _now()
            self._save()
            self._export_upstream_config()
        self._notify()
        return {"ok": True, "hash": digest}

    def status(self, openid: str) -> dict[str, Any]:
        now = _now()
        with self._lock:
            if self._prune_expired_leases(now):
                self._save()
            registered = [
                uid for uid, cfg in sorted(self._data["configs"].items())
                if isinstance(cfg, dict) and cfg.get("enabled") is True
            ]
            config_present = openid in self._data["configs"]
            config_hash = self._data["config_hashes"].get(openid, "")
            cookie = self._data["cookies"].get(openid)
            active_leases = [
                {
                    "lease_id": lease["lease_id"],
                    "classroom_id": lease["classroom_id"],
                    "assessment_type": lease["assessment_type"],
                    "assessment_id": lease["assessment_id"],
                    "mode": lease["mode"],
                    "owner": lease["owner"],
                    "expires_at": lease["expires_at"],
                }
                for lease in self._data["leases"].values()
                if lease.get("openid") == openid
            ]
            active_tasks = [
                self._public_task(task)
                for task in self._data["tasks"].values()
                if task.get("openid") == openid
            ]
            age_s = max(0.0, round(now - self._heartbeat_at, 3))
            extras = self.get_extras()
            redacted = redact_extras(extras)
            enabled_push = [
                svc["name"]
                for svc in redacted["send"]["services"]
                if svc.get("enabled") is True and svc.get("name")
            ]
            llm_ready = any(
                m.get("enabled") is True and m.get("baseURL") and m.get("apiKey_set") and m.get("model")
                for m in redacted["llm"]["models"]
            ) or bool(
                os.environ.get("YUKETANG_LLM_URL")
                and os.environ.get("YUKETANG_LLM_KEY")
                and os.environ.get("YUKETANG_LLM_MODEL")
            )
        extra_runtime = self._status_provider() if callable(self._status_provider) else {}
        return {
            "ok": True,
            "logged_in": isinstance(cookie, dict) and bool(cookie.get("cookie") or cookie.get("username")),
            "running": bool(self.daemon_wired and (openid in registered)),
            "uptime_s": int(max(0.0, now - self.started_at)),
            "daemon_wired": self.daemon_wired,
            "daemon": {
                "openids": registered,
                "age_s": age_s,
                **(extra_runtime if isinstance(extra_runtime, dict) else {}),
            },
            "config_present": config_present,
            "config_hash": config_hash,
            "cookie": cookie if isinstance(cookie, dict) else None,
            "leases": active_leases,
            "tasks": active_tasks,
            "capabilities": {
                "leases": True,
                "tasks": True,
                "quiz_takeover": True,
                "exam_takeover": True,
                "login_methods": ["qrcode", "cookie_import"],
                "auto_location_checkin": True,
                "auto_read_announcements": True,
                "auto_online_learning": True,
                "notify_slide_changes": True,
                "exam_master_slave_sync": True,
                "llm_configured": llm_ready,
                "push_services_enabled": enabled_push,
                "push_services_supported": ["wechat", "dingtalk", "feishu"],
                "locked_disabled": ["ppt", "si", "paper"],
            },
        }

    def set_login_session(self, session_id: str, session: dict[str, Any]) -> None:
        with self._lock:
            self._data["login_sessions"][session_id] = dict(session)
            self._save()

    def update_login_session(self, session_id: str, **fields: Any) -> None:
        with self._lock:
            session = self._data["login_sessions"].get(session_id)
            if not isinstance(session, dict):
                return
            session.update(fields)
            session["updated_at"] = _now()
            self._save()

    def start_login(self, openid: str, *, mode: str = "qrcode") -> dict[str, Any]:
        if not openid:
            return {"ok": False, "msg": "missing openid"}
        session_id = f"login-{secrets.token_hex(12)}"
        now = _now()
        with self._lock:
            self._data["login_sessions"][session_id] = {
                "session_id": session_id,
                "openid": openid,
                "mode": mode,
                "status": "pending",
                "qrcode_url": "",
                "msg": "请使用微信扫码登录，或通过 /v1/session/set 导入并核验有效 Cookie。",
                "created_at": now,
                "updated_at": now,
            }
            self._save()
        return {"ok": True, "session_id": session_id, "status": "pending"}

    def login_result(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            session = self._data["login_sessions"].get(session_id)
            if not isinstance(session, dict):
                return {"ok": False, "status": "not_found", "msg": "login session not found"}
            out = {
                "ok": True,
                "session_id": session["session_id"],
                "status": session["status"],
                "msg": session.get("msg", ""),
            }
            if session.get("qrcode_url"):
                out["qrcode_url"] = session["qrcode_url"]
            if session.get("username"):
                out["username"] = session["username"]
            if session.get("expires_at"):
                out["expires_at"] = session["expires_at"]
            return out

    def logout(self, openid: str) -> dict[str, Any]:
        if not openid:
            return {"ok": False, "msg": "missing openid"}
        with self._lock:
            self._data["cookies"].pop(openid, None)
            if openid in self._data["configs"] and isinstance(self._data["configs"][openid], dict):
                self._data["configs"][openid]["enabled"] = False
                self._data["config_hashes"][openid] = canonical_hash(self._data["configs"][openid])
                self._export_upstream_config()
            self._save()
        self._notify()
        return {"ok": True}

    def acquire_lease(
        self,
        openid: str,
        classroom_id: str,
        assessment_type: str,
        assessment_id: str,
        *,
        owner: str,
        mode: str = "takeover",
        ttl_s: float = DEFAULT_LEASE_TTL,
    ) -> dict[str, Any]:
        if not openid or not classroom_id or assessment_type not in {"quiz", "exam"} or not assessment_id or not owner:
            return {"ok": False, "error_code": "invalid_lease_request", "msg": "缺少有效的租约参数"}
        if mode not in {"takeover", "direct"}:
            return {"ok": False, "error_code": "invalid_lease_mode", "msg": "租约模式必须是 takeover 或 direct"}
        ttl = max(10.0, min(float(ttl_s or DEFAULT_LEASE_TTL), MAX_LEASE_TTL))
        key = _lease_key(openid, classroom_id, assessment_type, assessment_id)
        now = _now()
        with self._lock:
            self._prune_expired_leases(now)
            existing = self._data["leases"].get(key)
            if existing is not None:
                if existing.get("owner") == owner and existing.get("mode") == mode:
                    existing["expires_at"] = now + ttl
                    existing["updated_at"] = now
                    self._save()
                    return {"ok": True, "reused": True, "lease": dict(existing)}
                return {
                    "ok": False,
                    "error_code": "lease_conflict",
                    "msg": "当前测验/考试已存在互斥执行租约",
                    "holder": {
                        "owner": existing.get("owner"),
                        "mode": existing.get("mode"),
                        "expires_at": existing.get("expires_at"),
                    },
                }
            lease = {
                "lease_id": f"lease-{secrets.token_hex(12)}",
                "openid": openid,
                "classroom_id": classroom_id,
                "assessment_type": assessment_type,
                "assessment_id": assessment_id,
                "owner": owner,
                "mode": mode,
                "created_at": now,
                "updated_at": now,
                "expires_at": now + ttl,
            }
            self._data["leases"][key] = lease
            self._save()
            return {"ok": True, "reused": False, "lease": dict(lease)}

    def release_lease(self, openid: str, lease_id: str) -> dict[str, Any]:
        if not openid or not lease_id:
            return {"ok": False, "error_code": "invalid_lease_request", "msg": "缺少 openid 或 lease_id"}
        with self._lock:
            for key, lease in list(self._data["leases"].items()):
                if lease.get("lease_id") == lease_id:
                    if lease.get("openid") != openid:
                        return {"ok": False, "error_code": "lease_forbidden", "msg": "无权释放他人租约"}
                    del self._data["leases"][key]
                    self._save()
                    return {"ok": True, "released": True}
        return {"ok": True, "released": False}

    def submit_task(
        self,
        openid: str,
        classroom_id: str,
        assessment_type: str,
        assessment_id: str,
        *,
        owner: str = "bridge-takeover",
        question_count: int | None = None,
        auto_submit: bool = False,
        ttl_s: float = DEFAULT_LEASE_TTL,
    ) -> dict[str, Any]:
        """Idempotently enqueue an auto-takeover task and acquire its exclusive lease."""
        if not openid or not classroom_id or assessment_type not in {"quiz", "exam"} or not assessment_id:
            return {"ok": False, "error_code": "invalid_task_request", "msg": "缺少有效的任务参数"}
        if auto_submit:
            return {"ok": False, "error_code": "auto_submit_disallowed", "msg": "自动接管默认仅保存草稿，不允许自动交卷"}
        key = _lease_key(openid, classroom_id, assessment_type, assessment_id)
        now = _now()
        with self._lock:
            self._prune_expired_leases(now)
            for existing in self._data["tasks"].values():
                if existing.get("key") == key and existing.get("status") not in TASK_TERMINAL_STATES:
                    return {"ok": True, "reused": True, "task": self._public_task(existing)}
            lease_resp = self.acquire_lease(
                openid, classroom_id, assessment_type, assessment_id,
                owner=owner, mode="takeover", ttl_s=ttl_s,
            )
            if not lease_resp.get("ok"):
                return lease_resp
            lease = lease_resp["lease"]
            task_id = f"task-{secrets.token_hex(12)}"
            task = {
                "task_id": task_id,
                "key": key,
                "openid": openid,
                "classroom_id": classroom_id,
                "assessment_type": assessment_type,
                "assessment_id": assessment_id,
                "lease_id": lease["lease_id"],
                "owner": owner,
                "status": "queued",
                "saved_count": 0,
                "question_count": question_count if isinstance(question_count, int) and question_count >= 0 else None,
                "submission_state": "not_submitted",
                "auto_submit": False,
                "last_error": "",
                "receipt": None,
                "created_at": now,
                "updated_at": now,
            }
            self._data["tasks"][task_id] = task
            self._save()
        self._notify()
        return {"ok": True, "reused": False, "task": self._public_task(task), "lease": lease}

    def list_tasks(self, openid: str) -> dict[str, Any]:
        with self._lock:
            items = [
                self._public_task(task)
                for task in sorted(
                    self._data["tasks"].values(),
                    key=lambda t: t.get("created_at", 0),
                    reverse=True,
                )
                if task.get("openid") == openid
            ]
            return {"ok": True, "tasks": items}

    def cancel_task(self, openid: str, task_id: str) -> dict[str, Any]:
        with self._lock:
            task = self._data["tasks"].get(task_id)
            if not isinstance(task, dict) or task.get("openid") != openid:
                return {"ok": False, "error_code": "task_not_found", "msg": "未找到对应的接管任务"}
            if task.get("status") in TASK_TERMINAL_STATES:
                return {"ok": False, "error_code": "task_already_terminal", "msg": "任务已结束，无需取消"}
            if task.get("status") == "running":
                return {"ok": False, "error_code": "task_running", "msg": "任务正在执行中，暂不支持强制取消"}
            task["status"] = "cancelled"
            task["updated_at"] = _now()
            self._data["leases"].pop(task.get("key", ""), None)
            self._save()
            return {"ok": True, "task": self._public_task(task)}

    def next_queued_task(self) -> dict[str, Any] | None:
        with self._lock:
            queued = [
                task for task in self._data["tasks"].values()
                if task.get("status") == "queued"
            ]
            if not queued:
                return None
            queued.sort(key=lambda t: t.get("created_at", 0))
            return dict(queued[0])

    def get_task(self, openid: str, task_id: str) -> dict[str, Any]:
        with self._lock:
            task = self._data["tasks"].get(task_id)
            if not isinstance(task, dict) or task.get("openid") != openid:
                return {"ok": False, "error_code": "task_not_found", "msg": "未找到对应的接管任务"}
            return {"ok": True, "task": self._public_task(task)}

    def update_task(
        self,
        openid: str,
        task_id: str,
        lease_id: str,
        *,
        status: str,
        saved_count: int | None = None,
        question_count: int | None = None,
        submission_state: str | None = None,
        last_error: str = "",
        receipt: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if status not in TASK_VALID_STATES:
            return {"ok": False, "error_code": "invalid_task_status", "msg": "非法的任务状态"}
        now = _now()
        with self._lock:
            self._prune_expired_leases(now)
            task = self._data["tasks"].get(task_id)
            if not isinstance(task, dict) or task.get("openid") != openid:
                return {"ok": False, "error_code": "task_not_found", "msg": "未找到对应的接管任务"}
            if task.get("lease_id") != lease_id:
                return {"ok": False, "error_code": "lease_mismatch", "msg": "租约不匹配，拒绝更新任务回执"}
            lease = self._data["leases"].get(task.get("key", ""))
            if not isinstance(lease, dict) or lease.get("lease_id") != lease_id:
                return {"ok": False, "error_code": "lease_expired", "msg": "租约已过期或释放，拒绝写入"}
            if task.get("status") == "submitted" and status != "submitted":
                return {"ok": False, "error_code": "task_already_submitted", "msg": "任务已标记交卷，禁止回退覆盖"}
            task["status"] = status
            if isinstance(saved_count, int) and saved_count >= 0:
                task["saved_count"] = saved_count
            if isinstance(question_count, int) and question_count >= 0:
                task["question_count"] = question_count
            if submission_state in {"not_submitted", "submitted", "unverified"}:
                task["submission_state"] = submission_state
            task["last_error"] = str(last_error or "")[:500]
            if isinstance(receipt, dict):
                task["receipt"] = receipt
            task["updated_at"] = now
            self._heartbeat_at = now
            if status in TASK_TERMINAL_STATES:
                self._data["leases"].pop(task.get("key", ""), None)
            self._save()
            return {"ok": True, "task": self._public_task(task)}

    @staticmethod
    def _public_task(task: dict[str, Any]) -> dict[str, Any]:
        return {
            "task_id": task["task_id"],
            "classroom_id": task["classroom_id"],
            "assessment_type": task["assessment_type"],
            "assessment_id": task["assessment_id"],
            "status": task["status"],
            "saved_count": task.get("saved_count"),
            "question_count": task.get("question_count"),
            "submission_state": task.get("submission_state", "not_submitted"),
            "auto_submit": False,
            "last_error": task.get("last_error", ""),
            "receipt": task.get("receipt"),
            "created_at": task["created_at"],
            "updated_at": task["updated_at"],
        }
