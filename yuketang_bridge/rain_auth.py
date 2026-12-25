"""Official Rain Classroom QR code login and cookie verification.

Implements:
- Official WeChat QR code login over wss://{domain}/wsapp/ + POST /pc/web_login
- Official cookie verification via GET /api/v3/user/basic-info + /v2/api/web/userinfo
- Never implements CAPTCHA solving or anti-bot bypass.
"""
from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any
from zoneinfo import ZoneInfo

import requests

CHINA = ZoneInfo("Asia/Shanghai")
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
VALID_DOMAINS = {
    "www.yuketang.cn",
    "pro.yuketang.cn",
    "changjiang.yuketang.cn",
    "huanghe.yuketang.cn",
}
_EXPIRES_RE = re.compile(r"expires=([^;]+)", re.IGNORECASE)


def _normalize_domain(domain: str | None) -> str:
    candidate = str(domain or "www.yuketang.cn").strip().lower()
    if candidate not in VALID_DOMAINS:
        raise ValueError("unsupported Rain Classroom domain")
    return candidate


def _format_expiry(expires_ms: int | None) -> str:
    if not expires_ms or expires_ms <= 0:
        return ""
    return datetime.fromtimestamp(expires_ms / 1000.0, CHINA).strftime("%Y-%m-%d %H:%M")


def _extract_expiry_ms(response: requests.Response) -> int | None:
    timestamps: list[int] = []
    for raw in _EXPIRES_RE.findall(response.headers.get("Set-Cookie", "")):
        try:
            dt = parsedate_to_datetime(raw.strip())
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ZoneInfo("UTC"))
            timestamps.append(int(dt.timestamp() * 1000))
        except Exception:
            continue
    return min(timestamps) if timestamps else None


def verify_cookie(domain: str, cookie: str, *, timeout: float = 10.0) -> dict[str, Any]:
    """Verify a Rain Classroom cookie live and return normalized cookie metadata."""
    host = _normalize_domain(domain)
    cookie_text = str(cookie or "").strip()
    if not cookie_text or ("sessionid=" not in cookie_text and "csrftoken=" not in cookie_text):
        return {"ok": False, "error_code": "invalid_cookie", "msg": "Cookie 格式无效，需要包含 sessionid"}
    headers = {
        "User-Agent": DEFAULT_UA,
        "referer": f"https://{host}/web?next=/v2/web/index&type=3",
        "cookie": cookie_text,
    }
    try:
        basic = requests.get(f"https://{host}/api/v3/user/basic-info", headers=headers, timeout=timeout)
        basic_json = basic.json()
    except (requests.RequestException, ValueError):
        return {"ok": False, "error_code": "upstream_unreachable", "msg": "雨课堂接口暂不可达"}
    if basic_json.get("code") != 0:
        return {"ok": False, "error_code": "cookie_expired", "msg": "Cookie 已失效或未登录"}

    data = basic_json.get("data") if isinstance(basic_json.get("data"), dict) else {}
    username = str(data.get("name") or data.get("nickname") or "").strip()
    user_id = data.get("user_id") or data.get("id")
    if not username:
        try:
            info = requests.get(
                f"https://{host}/v2/api/web/userinfo",
                headers={**headers, "referer": f"https://{host}/v2/web/index"},
                timeout=timeout,
            ).json()
            rows = info.get("data") if isinstance(info.get("data"), list) else []
            if rows and isinstance(rows[0], dict):
                username = str(rows[0].get("name") or "").strip()
                user_id = user_id or rows[0].get("user_id") or rows[0].get("id")
        except (requests.RequestException, ValueError):
            pass

    return {
        "ok": True,
        "domain": host,
        "cookie": cookie_text,
        "username": username or "雨课堂用户",
        "user_id": user_id,
    }


def exchange_web_login(domain: str, user_id: Any, auth: Any, *, timeout: float = 10.0) -> dict[str, Any]:
    """Exchange official QR callback (UserID, Auth) for a Rain Classroom session cookie."""
    host = _normalize_domain(domain)
    headers = {
        "referer": f"https://{host}/web?next=/v2/web/index&type=3",
        "User-Agent": DEFAULT_UA,
        "Content-Type": "application/json",
    }
    res = requests.post(
        f"https://{host}/pc/web_login",
        headers=headers,
        json={"UserID": user_id, "Auth": auth},
        timeout=timeout,
    )
    cookie_text = "".join(f"{k}={v};" for k, v in res.cookies.items())
    if not cookie_text:
        return {"ok": False, "error_code": "login_exchange_failed", "msg": "雨课堂未返回登录 Cookie"}
    expires_ms = _extract_expiry_ms(res)
    verified = verify_cookie(host, cookie_text, timeout=timeout)
    if not verified.get("ok"):
        return verified
    return {
        **verified,
        "expires_ms": expires_ms or 0,
        "expires_at": _format_expiry(expires_ms),
    }


class QrLoginManager:
    """Runs official Rain Classroom QR login sessions in background threads."""

    def __init__(self, state: Any, *, wait_timeout_s: float = 120.0) -> None:
        self.state = state
        self.wait_timeout_s = wait_timeout_s
        self._lock = threading.Lock()
        self._threads: dict[str, threading.Thread] = {}

    def start(self, openid: str, domain: str, *, mode: str = "qrcode") -> dict[str, Any]:
        try:
            host = _normalize_domain(domain)
        except ValueError as exc:
            return {"ok": False, "error_code": "invalid_domain", "msg": str(exc)}

        session_id = f"login-{int(time.time())}-{abs(hash((openid, time.monotonic_ns()))) % 10**10:010d}"
        ready = threading.Event()
        initial: dict[str, Any] = {
            "session_id": session_id,
            "openid": openid,
            "domain": host,
            "mode": mode,
            "status": "pending",
            "qrcode_url": "",
            "msg": (
                "请使用微信扫描雨课堂二维码完成登录。"
                if mode == "qrcode"
                else "密码登录可能触发平台人机验证（本桥不绕过验证码），已改为发起官方微信扫码登录。"
            ),
            "created_at": time.time(),
            "updated_at": time.time(),
        }
        self.state.set_login_session(session_id, initial)

        def runner() -> None:
            try:
                asyncio.run(self._run_ws_login(session_id, openid, host, ready))
            except Exception as exc:
                self.state.update_login_session(
                    session_id,
                    status="failed",
                    msg=f"扫码登录异常: {type(exc).__name__}",
                )
            finally:
                ready.set()
                with self._lock:
                    self._threads.pop(session_id, None)

        thread = threading.Thread(target=runner, name=f"ykt-qr-{session_id}", daemon=True)
        with self._lock:
            self._threads[session_id] = thread
        thread.start()
        # Wait briefly so the caller immediately receives qrcode_url when reachable.
        ready.wait(timeout=9.5)
        return self.state.login_result(session_id)

    async def _run_ws_login(self, session_id: str, openid: str, domain: str, ready: threading.Event) -> None:
        import websockets

        uri = f"wss://{domain}/wsapp/"
        hello = {
            "op": "requestlogin",
            "role": "web",
            "version": 1.4,
            "type": "qrcode",
            "from": "web",
        }
        async with websockets.connect(uri, ping_timeout=30, ping_interval=10, open_timeout=15) as ws:
            await ws.send(json.dumps(hello))
            first: dict[str, Any] = {}
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                remaining = max(0.5, deadline - time.monotonic())
                raw = json.loads(await asyncio.wait_for(ws.recv(), timeout=remaining))
                if isinstance(raw, dict) and raw.get("qrcode"):
                    first = raw
                    break
            qrcode_url = str(first.get("qrcode") or "").strip()
            if not qrcode_url:
                self.state.update_login_session(session_id, status="failed", msg="雨课堂未返回二维码")
                ready.set()
                return
            self.state.update_login_session(
                session_id,
                status="pending",
                qrcode_url=qrcode_url,
                ticket=str(first.get("ticket") or ""),
            )
            ready.set()

            try:
                scanned = json.loads(await asyncio.wait_for(ws.recv(), timeout=self.wait_timeout_s))
            except asyncio.TimeoutError:
                self.state.update_login_session(session_id, status="expired", msg="二维码已过期，请重新发起登录")
                return
            user_id = scanned.get("UserID")
            auth = scanned.get("Auth")
            if not user_id or not auth:
                self.state.update_login_session(session_id, status="failed", msg="扫码回调缺少认证信息")
                return
            exchanged = await asyncio.to_thread(exchange_web_login, domain, user_id, auth)
            if not exchanged.get("ok"):
                self.state.update_login_session(
                    session_id,
                    status="failed",
                    msg=str(exchanged.get("msg") or "交换登录态失败"),
                )
                return
            self.state.set_cookie(
                openid,
                {
                    "cookie": exchanged["cookie"],
                    "username": exchanged["username"],
                    "user_id": exchanged.get("user_id"),
                    "domain": exchanged["domain"],
                    "expires_ms": exchanged.get("expires_ms", 0),
                    "expires_at": exchanged.get("expires_at", ""),
                    "updated_at": time.time(),
                },
            )
            self.state.update_login_session(
                session_id,
                status="success",
                username=exchanged["username"],
                expires_at=exchanged.get("expires_at", ""),
                msg="扫码登录成功",
            )
