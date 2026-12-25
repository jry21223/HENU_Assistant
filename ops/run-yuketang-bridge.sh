#!/usr/bin/env bash
set -euo pipefail

# Start the self-hosted Rain Classroom AES-256-GCM bridge on WSL.
# Required: HENU_BRIDGE_SECRET (at least 16 bytes, recommended 32+ random hex).
# Optional: BRIDGE_PORT (default 8788), BRIDGE_STATE_DIR, YUKETANG_DAEMON_DIR.

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-$REPO_ROOT/.venv/bin/python}"
HOST="${BRIDGE_HOST:-127.0.0.1}"
PORT="${BRIDGE_PORT:-8788}"
STATE_DIR="${BRIDGE_STATE_DIR:-$REPO_ROOT/data/yuketang-bridge}"
DAEMON_DIR="${YUKETANG_DAEMON_DIR:-}"
DAEMON_PYTHON="${YUKETANG_DAEMON_PYTHON:-}"

if [[ -z "${HENU_BRIDGE_SECRET:-}" ]]; then
  echo "Error: HENU_BRIDGE_SECRET is not set." >&2
  echo "Example: export HENU_BRIDGE_SECRET=\"\$(openssl rand -hex 32)\"" >&2
  exit 1
fi

ARGS=(--host "$HOST" --port "$PORT" --state-dir "$STATE_DIR")
if [[ -n "$DAEMON_DIR" ]]; then
  ARGS+=(--daemon-dir "$DAEMON_DIR")
fi
if [[ -n "$DAEMON_PYTHON" ]]; then
  ARGS+=(--daemon-python "$DAEMON_PYTHON")
fi

cd "$REPO_ROOT"
exec "$PYTHON_BIN" -m yuketang_bridge "${ARGS[@]}"
