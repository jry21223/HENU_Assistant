"""Signed, service-only KIT binding client; never exposed as an LLM tool."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import shlex
import time
from urllib.parse import urlsplit

import requests
import threading

_ORIG_POST = requests.post
_THREAD_LOCAL = threading.local()


def _pooled_session() -> requests.Session:
    session = getattr(_THREAD_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        _THREAD_LOCAL.session = session
    return session


ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
FIELDS = ("CORE_URL", "PORTAL_URL", "CLIENT_ID", "KEY_ID", "SECRET", "BOT_UUID")
_ENV_CACHE: dict[str, tuple[tuple[int, int, int] | None, dict[str, str]]] = {}


def read_env_file(path: Path, keys: set[str] | frozenset[str] | None = None) -> dict[str, str]:
    """Read and stat-cache raw key=value pairs from a .env file; parse only requested keys."""
    cache_key = str(path.resolve())
    try:
        st = os.stat(path)
        sig: tuple[int, int, int] | None = (st.st_ino, st.st_mtime_ns, st.st_size)
    except FileNotFoundError:
        sig = None
    cached = _ENV_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig:
        raw_map = cached[1]
    elif sig is None:
        raw_map = {}
        _ENV_CACHE[cache_key] = (None, raw_map)
    else:
        raw_map = {}
        try:
            content = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            _ENV_CACHE[cache_key] = (None, {})
            return {}
        for line in content.splitlines():
            key, sep, raw = line.partition("=")
            if sep:
                name = key.strip()
                if name:
                    raw_map[name] = raw
        if len(_ENV_CACHE) >= 16 and cache_key not in _ENV_CACHE:
            _ENV_CACHE.pop(next(iter(_ENV_CACHE)), None)
        _ENV_CACHE[cache_key] = (sig, raw_map)
    targets = raw_map.keys() if keys is None else (k for k in keys if k in raw_map)
    parsed: dict[str, str] = {}
    for name in targets:
        parts = shlex.split(raw_map[name], comments=True)
        parsed[name] = parts[0] if parts else ""
    return parsed


def kit_settings():
    values = read_env_file(ENV_FILE, {"HENU_KIT_" + field for field in FIELDS})
    settings = {
        field.lower(): os.environ.get(
            "HENU_KIT_" + field, values.get("HENU_KIT_" + field, "")
        ).strip()
        for field in FIELDS
    }
    if not any(settings.values()):
        return None
    if not all(settings.values()) or len(settings["secret"]) < 32:
        raise ValueError("incomplete KIT configuration")
    # Production routes Core through /account-auth and strips that prefix
    # before forwarding. The request signature still covers Core's path.
    for key in ("core_url", "portal_url"):
        parsed = urlsplit(settings[key])
        is_origin = parsed.path in ("", "/")
        is_core_proxy = (
            key == "core_url"
            and parsed.netloc == "henukit.cn"
            and parsed.path in ("/account-auth", "/account-auth/")
        )
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or "?" in settings[key]
            or "#" in settings[key]
            or not (is_origin or is_core_proxy)
        ):
            raise ValueError("KIT requires an approved HTTPS endpoint")
        settings[key] = settings[key].rstrip("/")
    return settings


class KitError(RuntimeError):
    def __init__(self, code="UNAVAILABLE"):
        self.code = code
        super().__init__(code)


def kit_request(settings, action, payload):
    if action not in {"start", "pending", "confirm", "status", "resolve", "unlink"}:
        raise KitError("INVALID_ACTION")
    path = "/api/v1/qq-bindings/" + action
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    stamp, nonce = str(int(time.time())), secrets.token_urlsafe(24)
    canonical = "\n".join(("POST", path, stamp, nonce, hashlib.sha256(raw).hexdigest()))
    signature = (
        base64.urlsafe_b64encode(
            hmac.new(
                settings["secret"].encode(), canonical.encode(), hashlib.sha256
            ).digest()
        )
        .decode()
        .rstrip("=")
    )
    try:
        poster = _pooled_session().post if requests.post is _ORIG_POST else requests.post
        with poster(
            settings["core_url"] + path,
            data=raw,
            timeout=(3, 8),
            allow_redirects=False,
            stream=True,
            auth=(settings["client_id"], settings["secret"]),
            headers={
                "Content-Type": "application/json",
                "X-Service-Id": settings["client_id"],
                "X-Key-Id": settings["key_id"],
                "X-Timestamp": stamp,
                "X-Nonce": nonce,
                "X-Signature": signature,
            },
        ) as response:
            content = bytearray()
            for chunk in response.iter_content(4096):
                content.extend(chunk)
                if len(content) > 8192:
                    raise KitError()
            envelope = json.loads(content)
            if response.status_code != 200:
                code = envelope.get("error", {}).get("code", "UNAVAILABLE")
                raise KitError(
                    code
                    if code
                    in {
                        "NOT_BOUND",
                        "ALREADY_BOUND",
                        "LINK_EXPIRED",
                        "APPROVAL_EXPIRED",
                        "WEB_APPROVAL_REQUIRED",
                        "RATE_LIMITED",
                    }
                    else "UNAVAILABLE"
                )
            data = envelope.get("data")
            if not isinstance(data, dict):
                raise KitError()
            return data
    except (requests.RequestException, ValueError, TypeError, AttributeError) as exc:
        raise KitError() from exc
