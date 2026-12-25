"""CLI entry point: python -m yuketang_bridge."""
from __future__ import annotations

import argparse
import os
import threading
from pathlib import Path

from yuketang_bridge.daemon_runner import DaemonSupervisor
from yuketang_bridge.rain_auth import QrLoginManager
from yuketang_bridge.server import create_server
from yuketang_bridge.state import BridgeState
from yuketang_bridge.worker_runner import TaskDispatcher


def main() -> None:
    parser = argparse.ArgumentParser(description="Self-hosted Rain Classroom AES-256-GCM Bridge")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1; terminate TLS via proxy)")
    parser.add_argument("--port", type=int, default=8788, help="Bind port (default: 8788)")
    parser.add_argument("--state-dir", default="./data/yuketang-bridge", help="Directory for persistent state.json")
    parser.add_argument("--daemon-dir", default="", help="Optional thuhollow2/yuketang directory to run and sync")
    parser.add_argument("--daemon-python", default="", help="Optional Python binary for the upstream daemon venv")
    parser.add_argument("--secret-env", default="HENU_BRIDGE_SECRET", help="Environment variable holding shared secret")
    parser.add_argument("--disable-dispatcher", action="store_true", help="Disable background quiz task dispatcher")
    args = parser.parse_args()

    secret = os.environ.get(args.secret_env, "").strip()
    if not secret:
        raise SystemExit(f"Missing secret in environment variable {args.secret_env}")

    daemon_dir = Path(args.daemon_dir) if args.daemon_dir else None
    state = BridgeState(Path(args.state_dir), daemon_dir=daemon_dir, daemon_wired=True)
    supervisor = DaemonSupervisor(state, daemon_dir, python_bin=args.daemon_python or None)
    dispatcher = TaskDispatcher(state) if not args.disable_dispatcher else None
    qr_login = QrLoginManager(state)

    def on_change() -> None:
        supervisor.notify()
        if dispatcher is not None:
            dispatcher.notify()

    state.set_hooks(
        on_change=on_change,
        status_provider=lambda: {"upstream_daemon": supervisor.info()},
    )
    supervisor.start()
    if dispatcher is not None:
        dispatcher.start()

    stop = threading.Event()

    def heartbeat_loop() -> None:
        while not stop.wait(30.0):
            state.heartbeat()

    hb = threading.Thread(target=heartbeat_loop, daemon=True)
    hb.start()

    server = create_server(args.host, args.port, secret, state, qr_login=qr_login)
    print(f"[yuketang_bridge] listening on http://{args.host}:{args.port} (healthz ready)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        if dispatcher is not None:
            dispatcher.stop()
        supervisor.stop()
        server.server_close()


if __name__ == "__main__":
    main()
