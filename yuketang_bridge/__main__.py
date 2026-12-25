"""CLI entry point: python -m yuketang_bridge."""
from __future__ import annotations

import argparse
import os
import threading
import time
from pathlib import Path

from yuketang_bridge.server import create_server
from yuketang_bridge.state import BridgeState


def main() -> None:
    parser = argparse.ArgumentParser(description="Self-hosted Rain Classroom AES-256-GCM Bridge")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1; terminate TLS via proxy)")
    parser.add_argument("--port", type=int, default=8788, help="Bind port (default: 8788)")
    parser.add_argument("--state-dir", default="./data/yuketang-bridge", help="Directory for persistent state.json")
    parser.add_argument("--daemon-dir", default="", help="Optional thuhollow2/yuketang directory to export config.json")
    parser.add_argument("--secret-env", default="HENU_BRIDGE_SECRET", help="Environment variable holding shared secret")
    args = parser.parse_args()

    secret = os.environ.get(args.secret_env, "").strip()
    if not secret:
        raise SystemExit(f"Missing secret in environment variable {args.secret_env}")

    state = BridgeState(
        Path(args.state_dir),
        daemon_dir=Path(args.daemon_dir) if args.daemon_dir else None,
        daemon_wired=True,
    )

    stop = threading.Event()

    def heartbeat_loop() -> None:
        while not stop.wait(30.0):
            state.heartbeat()

    hb = threading.Thread(target=heartbeat_loop, daemon=True)
    hb.start()

    server = create_server(args.host, args.port, secret, state)
    print(f"[yuketang_bridge] listening on http://{args.host}:{args.port} (healthz ready)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()


if __name__ == "__main__":
    main()
