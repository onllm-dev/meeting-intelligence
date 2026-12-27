#!/usr/bin/env bash
# Start Meeting Intelligence: the backend (uvicorn) and the frontend (vite).
# Ctrl-C stops both. Logs go to data/logs/.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

BACKEND_PORT="${BACKEND_PORT:-7461}"
FRONTEND_PORT="${FRONTEND_PORT:-7462}"
LOG_DIR="$ROOT/data/logs"
mkdir -p "$LOG_DIR"

if [ ! -x .venv/bin/python ]; then
    echo "No app environment found. Run ./setup.sh first." >&2
    exit 1
fi
if [ ! -x frontend/node_modules/.bin/vite ]; then
    echo "Frontend packages are missing. Run ./setup.sh first." >&2
    exit 1
fi

# The frontend calls the backend at this address. Set VITE_API_BASE yourself
# when the backend runs somewhere else.
export VITE_API_BASE="${VITE_API_BASE:-http://localhost:$BACKEND_PORT}"

BACKEND_LOG="$LOG_DIR/backend.log"
FRONTEND_LOG="$LOG_DIR/frontend.log"

echo "Starting Meeting Intelligence..."
.venv/bin/python -m uvicorn backend.main:app \
    --host 127.0.0.1 --port "$BACKEND_PORT" \
    >"$BACKEND_LOG" 2>&1 &
BACKEND_PID=$!

(
    cd frontend
    exec ./node_modules/.bin/vite --host 127.0.0.1 --port "$FRONTEND_PORT"
) >"$FRONTEND_LOG" 2>&1 &
FRONTEND_PID=$!

cleanup() {
    trap - INT TERM EXIT
    echo ""
    echo "Stopping Meeting Intelligence..."
    kill "$FRONTEND_PID" 2>/dev/null || true
    kill "$BACKEND_PID" 2>/dev/null || true
    wait "$FRONTEND_PID" 2>/dev/null || true
    wait "$BACKEND_PID" 2>/dev/null || true
    echo "Stopped."
}
trap cleanup INT TERM EXIT

sleep 2
if ! kill -0 "$BACKEND_PID" 2>/dev/null; then
    echo "The backend exited during startup. Last log lines:" >&2
    tail -n 30 "$BACKEND_LOG" >&2 || true
    exit 1
fi

echo ""
echo "Meeting Intelligence is running:"
echo "  Open:    http://localhost:$FRONTEND_PORT"
echo "  Backend: http://127.0.0.1:$BACKEND_PORT"
echo "  Logs:    $BACKEND_LOG"
echo "           $FRONTEND_LOG"
echo ""
echo "Press Ctrl-C to stop both."

wait
