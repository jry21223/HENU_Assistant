"""服务器 A（LangBot 插件）侧的桥客户端。

经公网以 AES-256-GCM 加密信封调用守护进程（服务器 B）的 bridge.py：
配置推送、实时状态、账号密码登录。HTTPS 认证服务端，AES-GCM 保护载荷。
客户端拒绝重复响应；请求关联协议升级需要桥端共同支持。

配置（环境变量，与 HENU_MASTER_KEY 同一 .env）：
  HENU_BRIDGE_URL      必须为 HTTPS 地址
  HENU_BRIDGE_SECRET   与 B 侧 config.json bridge.secret 相同
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import shlex
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from henu_plugin.kit_client import read_env_file

_ORIG_POST = requests.post
_THREAD_LOCAL = threading.local()

KEY_INFO = b"henu-bridge-v1:"
DEFAULT_TIMEOUT = 3.0
TS_WINDOW_SECONDS = 300
ENV_FILE = Path(__file__).resolve().parents[1] / '.env'
_SEEN_RESPONSES: OrderedDict[str, float] = OrderedDict()
_REPLAY_LOCK = threading.Lock()


class BridgeError(RuntimeError):
    """桥调用失败（未配置、网络不可达、认证被拒、响应不合法）。"""


def bridge_settings() -> dict[str, str] | None:
    """未配置时返回 None——桥是可选增强，不影响本地命令成功。"""
    try:
        values = read_env_file(ENV_FILE, {'HENU_BRIDGE_URL', 'HENU_BRIDGE_SECRET'})
    except (OSError, ValueError) as exc:
        raise BridgeError('桥配置文件无法读取或格式错误') from exc
    url = os.environ.get("HENU_BRIDGE_URL", values.get('HENU_BRIDGE_URL', '')).strip().rstrip("/")
    secret = os.environ.get("HENU_BRIDGE_SECRET", values.get('HENU_BRIDGE_SECRET', '')).strip()
    if not url or not secret:
        return None
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise BridgeError('桥地址必须是无认证参数的 HTTPS 地址')
    return {"url": url, "secret": secret}


def canonical_hash(config: Any) -> str:
    """与 B 侧 bridge.config_hash 完全一致的规范化哈希。输入应为 sanitize 后的配置。"""
    canonical = json.dumps(config, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _derive_key(secret: str) -> bytes:
    return hashlib.sha256(KEY_INFO + secret.encode("utf-8")).digest()


def _seal(secret: str, path: str, payload: dict[str, Any]) -> bytes:
    ts = int(time.time())
    nonce = secrets.token_hex(8)
    aad = f"{path}|{ts}|{nonce}".encode("utf-8")
    gcm_nonce = secrets.token_bytes(12)
    ct = AESGCM(_derive_key(secret)).encrypt(gcm_nonce, json.dumps(payload).encode("utf-8"), aad)
    return json.dumps({"v": 1, "ts": ts, "nonce": nonce,
                       "ct": base64.b64encode(gcm_nonce + ct).decode("ascii")}).encode("utf-8")


def _open(secret: str, path: str, body: bytes) -> dict[str, Any]:
    try:
        envelope = json.loads(body.decode("utf-8"))
        if envelope.get('v') != 1:
            raise ValueError('unsupported envelope version')
        ts = int(envelope["ts"])
        nonce = str(envelope["nonce"])
        blob = base64.b64decode(envelope["ct"], validate=True)
    except Exception as exc:
        raise BridgeError("桥响应信封不合法") from exc
    if abs(int(time.time()) - ts) > TS_WINDOW_SECONDS:
        raise BridgeError("桥响应时间戳超出窗口")
    aad = f"{path}|{ts}|{nonce}".encode("utf-8")
    try:
        plain = AESGCM(_derive_key(secret)).decrypt(blob[:12], blob[12:], aad)
    except Exception as exc:
        raise BridgeError("桥响应解密失败") from exc
    try:
        result = json.loads(plain.decode("utf-8"))
    except Exception as exc:
        raise BridgeError("桥响应明文不是合法 JSON") from exc
    if not isinstance(result, dict):
        raise BridgeError('桥响应必须是 JSON 对象')
    fingerprint = hashlib.sha256(body).hexdigest()
    now = time.time()
    with _REPLAY_LOCK:
        while _SEEN_RESPONSES:
            oldest_key, oldest_deadline = next(iter(_SEEN_RESPONSES.items()))
            if oldest_deadline < now:
                _SEEN_RESPONSES.popitem(last=False)
            else:
                break
        if fingerprint in _SEEN_RESPONSES or len(_SEEN_RESPONSES) >= 10000:
            raise BridgeError('桥响应重复或重放窗口已满')
        _SEEN_RESPONSES[fingerprint] = ts + TS_WINDOW_SECONDS
    return result


def _pooled_session() -> requests.Session:
    session = getattr(_THREAD_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        _THREAD_LOCAL.session = session
    return session


def call(path: str, payload: dict[str, Any], timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    settings = bridge_settings()
    if settings is None:
        raise BridgeError("桥未配置（HENU_BRIDGE_URL / HENU_BRIDGE_SECRET）")
    body = _seal(settings["secret"], path, payload)
    try:
        poster = _pooled_session().post if requests.post is _ORIG_POST else requests.post
        response = poster(
            settings["url"] + path, data=body,
            headers={"Content-Type": "application/json"},
            timeout=timeout,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise BridgeError(f"桥不可达: {type(exc).__name__}") from exc
    if response.status_code == 401:
        raise BridgeError("桥拒绝认证")
    if response.status_code != 200:
        raise BridgeError(f"桥返回 HTTP {response.status_code}")
    return _open(settings["secret"], path, response.content)


def push_config(openid: str, sanitized_config: dict[str, Any], timeout: float = 3.0) -> dict[str, Any]:
    """推送净化后的完整配置（含真实令牌，仅在加密信封内传输）。"""
    return call(
        "/v1/config",
        {"openid": openid, "config": sanitized_config, "hash": canonical_hash(sanitized_config)},
        timeout=timeout,
    )


def fetch_status(openid: str, timeout: float = 2.5) -> dict[str, Any]:
    return call("/v1/status", {"openid": openid}, timeout=timeout)


def login_password(openid: str, account: str, password: str, timeout: float = 10.0) -> dict[str, Any]:
    """启动守护进程侧的账号密码登录（无头浏览器自动过验证码）。"""
    return call(
        "/v1/login/password",
        {"openid": openid, "account": account, "password": password},
        timeout=timeout,
    )


def login_result(session_id: str, timeout: float = 3.0) -> dict[str, Any]:
    return call("/v1/login/result", {"session_id": session_id}, timeout=timeout)


def logout(openid: str, timeout: float = 5.0) -> dict[str, Any]:
    """清除守护进程侧该 openid 的登录态（cookie）。"""
    return call("/v1/logout", {"openid": openid}, timeout=timeout)
