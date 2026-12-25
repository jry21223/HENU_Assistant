"""Supervise the upstream thuhollow2/yuketang main.py daemon process."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from yuketang_bridge.config_adapter import build_upstream_config, upstream_user_name


class DaemonSupervisor:
    def __init__(
        self,
        state: Any,
        daemon_dir: Path | None,
        *,
        python_bin: str | None = None,
    ) -> None:
        self.state = state
        self.daemon_dir = Path(daemon_dir) if daemon_dir else None
        self.python_bin = python_bin or os.environ.get("YUKETANG_DAEMON_PYTHON") or os.sys.executable
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._proc: subprocess.Popen[bytes] | None = None
        self._last_hash = ""
        self._last_error = ""
        self._started_at = 0.0
        self._thread: threading.Thread | None = None

    def available(self) -> bool:
        return bool(self.daemon_dir and (self.daemon_dir / "main.py").is_file())

    def notify(self) -> None:
        self._wake.set()

    def start(self) -> None:
        if not self.available():
            return
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="ykt-daemon-sup", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        with self._lock:
            self._terminate_locked()

    def info(self) -> dict[str, Any]:
        with self._lock:
            running = self._proc is not None and self._proc.poll() is None
            return {
                "installed": self.available(),
                "daemon_dir": str(self.daemon_dir) if self.daemon_dir else "",
                "running": running,
                "pid": self._proc.pid if running and self._proc else None,
                "started_at": self._started_at if running else 0.0,
                "last_error": self._last_error,
            }

    def sync_files(self) -> tuple[str, int]:
        """Write config.json and per-user cookie files; return (digest, active_count)."""
        assert self.daemon_dir is not None
        snapshot = self.state.export_snapshot()
        configs = snapshot["configs"]
        cookies = snapshot["cookies"]
        extras = snapshot["extras"]
        upstream = build_upstream_config(configs, extras=extras)

        cookie_dir = self.daemon_dir / "data" / "cookie"
        cookie_dir.mkdir(parents=True, exist_ok=True)
        active = 0
        cookie_hashes: dict[str, str] = {}
        for openid, cfg in sorted(configs.items()):
            cookie_info = cookies.get(openid)
            if not isinstance(cookie_info, dict) or not cookie_info.get("cookie"):
                continue
            expires_ms = int(cookie_info.get("expires_ms") or 0)
            username = str(cookie_info.get("username") or upstream_user_name(openid))
            name = upstream_user_name(openid)
            content = f"{cookie_info['cookie']}\n{expires_ms if expires_ms > 0 else ''}\n{username}"
            self._atomic_write(cookie_dir / f"cookie_{name}.txt", content)
            cookie_hashes[openid] = hashlib.sha256(content.encode("utf-8")).hexdigest()
            if cfg.get("enabled") is True:
                active += 1

        cfg_text = json.dumps(upstream, ensure_ascii=False, indent=2)
        self._atomic_write(self.daemon_dir / "config.json", cfg_text)
        digest = hashlib.sha256(
            (cfg_text + json.dumps(cookie_hashes, sort_keys=True)).encode("utf-8")
        ).hexdigest()
        return digest, active

    @staticmethod
    def _atomic_write(target: Path, text: str) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".ykt-", suffix=".tmp", dir=str(target.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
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

    def _terminate_locked(self) -> None:
        if self._proc is None:
            return
        proc = self._proc
        self._proc = None
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(timeout=15.0)
            self._wake.clear()
            if self._stop.is_set():
                break
            try:
                digest, active = self.sync_files()
                with self._lock:
                    alive = self._proc is not None and self._proc.poll() is None
                    if active == 0:
                        if alive:
                            self._terminate_locked()
                        self._last_hash = digest
                        self._last_error = ""
                        continue
                    if alive and digest == self._last_hash:
                        self.state.heartbeat()
                        continue
                    if alive:
                        self._terminate_locked()
                    env = {**os.environ, "YUKETANG_HOME": str(self.daemon_dir), "PYTHONUNBUFFERED": "1"}
                    self._proc = subprocess.Popen(
                        [self.python_bin, "-u", "main.py"],
                        cwd=str(self.daemon_dir),
                        env=env,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    self._started_at = time.time()
                    self._last_hash = digest
                    self._last_error = ""
                    self.state.heartbeat()
            except Exception as exc:
                with self._lock:
                    self._last_error = type(exc).__name__
