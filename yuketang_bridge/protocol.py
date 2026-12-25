"""AES-256-GCM envelope protocol matching henu_plugin/bridge_client.py (henu-bridge-v1:)."""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEY_INFO = b"henu-bridge-v1:"
TS_WINDOW_SECONDS = 300
MAX_REPLAY_ENTRIES = 10000


class ProtocolError(ValueError):
    """Envelope invalid, expired, replayed, or authentication failed."""


def canonical_hash(config: Any) -> str:
    """Must match henu_plugin.bridge_client.canonical_hash exactly."""
    canonical = json.dumps(config, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def derive_key(secret: str) -> bytes:
    return hashlib.sha256(KEY_INFO + secret.encode("utf-8")).digest()


class ReplayWindow:
    def __init__(self, max_entries: int = MAX_REPLAY_ENTRIES) -> None:
        self._lock = threading.Lock()
        self._seen: dict[str, float] = {}
        self._max_entries = max_entries

    def check_and_record(self, fingerprint: str, expires_at: float) -> None:
        now = time.time()
        with self._lock:
            for key, deadline in list(self._seen.items()):
                if deadline < now:
                    del self._seen[key]
            if fingerprint in self._seen:
                raise ProtocolError("replayed request")
            if len(self._seen) >= self._max_entries:
                raise ProtocolError("replay window full")
            self._seen[fingerprint] = expires_at


def open_envelope(
    secret: str,
    path: str,
    body: bytes,
    replay_window: ReplayWindow | None = None,
) -> dict[str, Any]:
    try:
        envelope = json.loads(body.decode("utf-8"))
        if not isinstance(envelope, dict) or envelope.get("v") != 1:
            raise ProtocolError("unsupported envelope version")
        ts = int(envelope["ts"])
        nonce = str(envelope["nonce"])
        blob = base64.b64decode(envelope["ct"], validate=True)
        if len(blob) < 28:
            raise ProtocolError("ciphertext too short")
    except ProtocolError:
        raise
    except Exception as exc:
        raise ProtocolError("invalid envelope") from exc

    if abs(int(time.time()) - ts) > TS_WINDOW_SECONDS:
        raise ProtocolError("timestamp out of window")

    aad = f"{path}|{ts}|{nonce}".encode("utf-8")
    try:
        plain = AESGCM(derive_key(secret)).decrypt(blob[:12], blob[12:], aad)
    except Exception as exc:
        raise ProtocolError("authentication failed") from exc

    try:
        payload = json.loads(plain.decode("utf-8"))
    except Exception as exc:
        raise ProtocolError("invalid json payload") from exc

    if not isinstance(payload, dict):
        raise ProtocolError("payload must be json object")

    if replay_window is not None:
        fingerprint = hashlib.sha256(body).hexdigest()
        replay_window.check_and_record(fingerprint, ts + TS_WINDOW_SECONDS)

    return payload


def seal_envelope(secret: str, path: str, payload: dict[str, Any]) -> bytes:
    ts = int(time.time())
    nonce = secrets.token_hex(8)
    aad = f"{path}|{ts}|{nonce}".encode("utf-8")
    gcm_nonce = secrets.token_bytes(12)
    ct = AESGCM(derive_key(secret)).encrypt(
        gcm_nonce,
        json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        aad,
    )
    return json.dumps(
        {
            "v": 1,
            "ts": ts,
            "nonce": nonce,
            "ct": base64.b64encode(gcm_nonce + ct).decode("ascii"),
        }
    ).encode("utf-8")
