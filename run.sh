#!/usr/bin/env bash
# Run AdPilot locally: mocks (only if .env points at them) → seed → data → server on :8080.
#   ./run.sh            start everything
#   ./run.sh --no-mocks use the real APIs configured in .env (sandbox / test account)
set -euo pipefail
cd "$(dirname "$0")"
SHELL_AS_OF="${AS_OF:-}"
if [ -f .env ]; then set -a; . ./.env; set +a; fi
# Dates roll forward by themselves (adpilot/data/store.py): an old AS_OF line in .env must not freeze "today".
if [ -n "$SHELL_AS_OF" ]; then export AS_OF="$SHELL_AS_OF"; else unset AS_OF; fi
PORT="${PORT:-8080}"
WRAP=()
if [ -x "$HOME/.local/bin/safe.sh" ]; then WRAP=("$HOME/.local/bin/safe.sh" -m 1500M); fi

MOCK_PID=""
cleanup() { if [ -n "$MOCK_PID" ]; then kill "$MOCK_PID" 2>/dev/null || true; fi; }
trap cleanup EXIT INT TERM

uses_mock() { case "${META_GRAPH_BASE:-http://127.0.0.1:8781}${GOOGLE_ADS_BASE:-http://127.0.0.1:8782}" in *127.0.0.1*|*localhost*) return 0;; *) return 1;; esac; }

if [ "${1:-}" != "--no-mocks" ] && uses_mock; then
  echo "Starting local Meta + Google Ads mocks…"
  "${WRAP[@]}" uv run python scripts/run_mocks.py > var/mocks.log 2>&1 &
  MOCK_PID=$!
  for _ in $(seq 1 50); do
    if curl -sf "http://127.0.0.1:8781/__mock__/state" >/dev/null 2>&1; then break; fi
    sleep 0.2
  done
fi

echo "Seeding ad platforms (idempotent)…"
"${WRAP[@]}" uv run python scripts/seed_platforms.py
echo "Loading performance data…"
"${WRAP[@]}" uv run python scripts/load_data.py
echo "AdPilot on http://127.0.0.1:${PORT}"
"${WRAP[@]}" uv run uvicorn adpilot.server:app --host 127.0.0.1 --port "$PORT" --ws-ping-interval 20 --ws-ping-timeout 30
