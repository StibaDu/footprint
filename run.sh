#!/bin/zsh
set -euo pipefail
cd "$(dirname "$0")"

PORT="${FOOTPRINT_PORT:-8765}"

if [ ! -d ".venv" ]; then
  echo "Installing dependencies with uv…"
  uv sync
fi

echo "Starting Footprint on http://127.0.0.1:${PORT}"
echo "Your data stays in ~/Library/Application Support/Footprint. Press Ctrl+C to stop."

( sleep 1.5; open "http://127.0.0.1:${PORT}" >/dev/null 2>&1 || true ) &

exec uv run uvicorn app.main:app --host 127.0.0.1 --port "${PORT}"
