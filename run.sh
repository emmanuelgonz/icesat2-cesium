#!/usr/bin/env bash
# Start the ICESat-2 tracker with the chat server on port 8765.
# The CreateAI service token is loaded from ~/.config/createai/env (outside this synced folder)
# and exported only to the server process.
set -euo pipefail
cd "$(dirname "$0")"
ENV_FILE="${CREATEAI_ENV_FILE:-$HOME/.config/createai/env}"
if [[ ! -r "$ENV_FILE" ]]; then
  echo "Missing $ENV_FILE. Create it with one line: CREATEAI_API_KEY=\"<your CreateAI token>\"" >&2
  exit 1
fi
set -a
. "$ENV_FILE"
set +a
exec .venv/bin/uvicorn server:app --port "${PORT:-8765}"
