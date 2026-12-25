"""HTTP server exposing henu-bridge-v1 AES-256-GCM endpoints."""
from __future__ import annotations

import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from yuketang_bridge.config_adapter import redact_extras
from yuketang_bridge.protocol import ProtocolError, ReplayWindow, open_envelope, seal_envelope
from yuketang_bridge.rain_auth import QrLoginManager, verify_cookie
from yuketang_bridge.state import BridgeState

MAX_BODY_BYTES = 1_000_000


def create_server(
    host: str,
    port: int,
    secret: str,
    state: BridgeState,
    *,
    qr_login: QrLoginManager | None = None,
) -> ThreadingHTTPServer:
    if not secret or len(secret.encode("utf-8")) < 16:
        raise ValueError("Bridge secret must be at least 16 bytes")
    replay = ReplayWindow()

    def dispatch(path: str, payload: dict[str, Any]) -> dict[str, Any]:
        openid = str(payload.get("openid") or "").strip()
        if path == "/v1/config":
            cfg = payload.get("config")
            claimed = payload.get("hash")
            return state.push_config(openid, cfg if isinstance(cfg, dict) else {}, str(claimed) if claimed else None)
        if path == "/v1/status":
            return state.status(openid)
        if path == "/v1/login/start":
            if qr_login is not None:
                return qr_login.start(openid, state.get_domain(openid), mode="qrcode")
            return state.start_login(openid, mode="qrcode")
        if path == "/v1/login/password":
            # Never bypass CAPTCHAs or log account/password!
            if qr_login is not None:
                return qr_login.start(openid, state.get_domain(openid), mode="password_qr_fallback")
            return state.start_login(openid, mode="password")
        if path == "/v1/login/result":
            return state.login_result(str(payload.get("session_id") or "").strip())
        if path == "/v1/session/set":
            if not openid:
                return {"ok": False, "error_code": "invalid_request", "msg": "missing openid"}
            domain = str(payload.get("domain") or state.get_domain(openid)).strip()
            cookie_text = str(payload.get("cookie") or "").strip()
            if payload.get("skip_verify") is True:
                return {"ok": False, "error_code": "verification_required", "msg": "Cookie 导入必须经过官方接口核验"}
            verified = verify_cookie(domain, cookie_text)
            if not verified.get("ok"):
                return verified
            state.set_cookie(
                openid,
                {
                    "cookie": verified["cookie"],
                    "username": verified["username"],
                    "user_id": verified.get("user_id"),
                    "domain": verified["domain"],
                    "expires_ms": int(payload.get("expires_ms") or 0),
                    "expires_at": str(payload.get("expires_at") or ""),
                    "updated_at": time.time(),
                },
            )
            return {
                "ok": True,
                "username": verified["username"],
                "domain": verified["domain"],
                "logged_in": True,
            }
        if path == "/v1/logout":
            return state.logout(openid)
        if path == "/v1/lease/acquire":
            return state.acquire_lease(
                openid,
                str(payload.get("classroom_id") or "").strip(),
                str(payload.get("assessment_type") or "").strip(),
                str(payload.get("assessment_id") or "").strip(),
                owner=str(payload.get("owner") or "").strip(),
                mode=str(payload.get("mode") or "takeover").strip(),
                ttl_s=float(payload.get("ttl_s") or 180.0),
            )
        if path == "/v1/lease/release":
            return state.release_lease(openid, str(payload.get("lease_id") or "").strip())
        if path == "/v1/task/submit":
            return state.submit_task(
                openid,
                str(payload.get("classroom_id") or "").strip(),
                str(payload.get("assessment_type") or "").strip(),
                str(payload.get("assessment_id") or "").strip(),
                owner=str(payload.get("owner") or "bridge-takeover").strip(),
                question_count=payload.get("question_count") if type(payload.get("question_count")) is int else None,
                auto_submit=bool(payload.get("auto_submit", False)),
                ttl_s=float(payload.get("ttl_s") or 180.0),
            )
        if path == "/v1/task/status":
            return state.get_task(openid, str(payload.get("task_id") or "").strip())
        if path == "/v1/task/list":
            return state.list_tasks(openid)
        if path == "/v1/task/cancel":
            return state.cancel_task(openid, str(payload.get("task_id") or "").strip())
        if path == "/v1/task/update":
            return state.update_task(
                openid,
                str(payload.get("task_id") or "").strip(),
                str(payload.get("lease_id") or "").strip(),
                status=str(payload.get("status") or "").strip(),
                saved_count=payload.get("saved_count") if type(payload.get("saved_count")) is int else None,
                question_count=payload.get("question_count") if type(payload.get("question_count")) is int else None,
                submission_state=str(payload.get("submission_state")).strip() if payload.get("submission_state") else None,
                last_error=str(payload.get("last_error") or ""),
                receipt=payload.get("receipt") if isinstance(payload.get("receipt"), dict) else None,
            )
        if path == "/v1/extras/get":
            return {"ok": True, "extras": redact_extras(state.get_extras())}
        if path == "/v1/extras/set":
            extras = payload.get("extras")
            return state.set_extras(extras if isinstance(extras, dict) else {})
        return {"ok": False, "error_code": "unknown_route", "msg": "unknown endpoint"}

    known_paths = {
        "/v1/config",
        "/v1/status",
        "/v1/login/start",
        "/v1/login/password",
        "/v1/login/result",
        "/v1/session/set",
        "/v1/logout",
        "/v1/lease/acquire",
        "/v1/lease/release",
        "/v1/task/submit",
        "/v1/task/status",
        "/v1/task/list",
        "/v1/task/cancel",
        "/v1/task/update",
        "/v1/extras/get",
        "/v1/extras/set",
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _send_json(self, code: int, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path == "/healthz":
                body = json.dumps({"ok": True, "service": "yuketang-bridge"}).encode("utf-8")
                self._send_json(200, body)
                return
            self._send_json(404, b'{"ok":false,"msg":"not found"}')

        def do_POST(self) -> None:
            if self.path not in known_paths:
                self._send_json(404, b'{"ok":false,"msg":"not found"}')
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(400, b'{"ok":false,"msg":"bad length"}')
                return
            if length <= 0 or length > MAX_BODY_BYTES:
                self._send_json(413, b'{"ok":false,"msg":"invalid body size"}')
                return
            raw = self.rfile.read(length)
            try:
                payload = open_envelope(secret, self.path, raw, replay_window=replay)
            except ProtocolError:
                self._send_json(401, b'{"ok":false,"msg":"unauthorized"}')
                return
            try:
                result = dispatch(self.path, payload)
            except Exception:
                result = {"ok": False, "error_code": "internal_error", "msg": "internal server error"}
            self._send_json(200, seal_envelope(secret, self.path, result))

    return ThreadingHTTPServer((host, port), Handler)
