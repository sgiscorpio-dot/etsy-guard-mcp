#!/usr/bin/env bash
set -euo pipefail

export MCP_TRANSPORT="${MCP_TRANSPORT:-streamable-http}"
export HOST="${HOST:-0.0.0.0}"
export PORT="${PORT:-8000}"

exec uv run --no-dev uvicorn server:app \
  --host "${HOST}" \
  --port "${PORT}" \
  --proxy-headers \
  --forwarded-allow-ips="*"
