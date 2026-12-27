#!/usr/bin/env bash
# Start a throwaway backend for Playwright on 127.0.0.1:7471.
#
# Every path lives under MI_E2E_DIR (created by playwright.config.ts): the
# database, data folder, imported meetings and the .env the onboarding specs
# write to. Nothing here can reach the real .env, the real data folder or the
# live backend on 7461.
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/../../.." && pwd)
cd "$ROOT"

E2E_DIR=${MI_E2E_DIR:?MI_E2E_DIR must be set by playwright.config.ts}
PORT=${MI_E2E_BACKEND_PORT:-7471}

export OLLIE_ENV_FILE="$E2E_DIR/.env"
export OLLIE_DATA_DIR="$E2E_DIR/data"
export OLLIE_DB_PATH="$E2E_DIR/data/meetings.db"
export OLLIE_THUMBS_DIR="$E2E_DIR/data/thumbs"
export OLLIE_LOGS_DIR="$E2E_DIR/data/logs"
export OLLIE_IMPORTED_DIR="$E2E_DIR/data/imported"
export OLLIE_PIPELINE_LOCK="$E2E_DIR/data/pipeline.lock"
export OLLIE_MEETINGS_ROOT="$E2E_DIR/recordings"

mkdir -p "$E2E_DIR/data" "$E2E_DIR/recordings"
# The wizard appends key lines to this file; it is never the repo-root .env.
: > "$OLLIE_ENV_FILE"

if [ ! -f "$OLLIE_DB_PATH" ]; then
  .venv/bin/python frontend/tests/e2e/seed_e2e.py
fi

# The retention watcher must not run against the imported recordings' real
# folders during a test run. The seed also stores retention_days=0.
export OLLIE_RETENTION_START_DELAY_S=86400

exec .venv/bin/python -m uvicorn backend.main:app \
  --host 127.0.0.1 --port "$PORT" --log-level warning
