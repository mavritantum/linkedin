#!/usr/bin/env bash
# Run on your own machine (not in the sandbox): signs in to LinkedIn once,
# lets the sandbox reach the server, then serves the LinkedIn MCP on localhost:8080.
# Stop with Ctrl+C. Re-run with --login to sign in again after the session expires.
set -euo pipefail

PORT="${LINKEDIN_MCP_PORT:-8080}"
PKG="mcp-server-linkedin@latest"

if ! command -v uvx >/dev/null 2>&1; then
  echo "uvx not found. Install uv first: brew install uv" >&2
  exit 1
fi

if [ "${1:-}" = "--login" ] || [ ! -d "$HOME/.linkedin-mcp/profile" ]; then
  echo "Opening a browser window: sign in to LinkedIn, then wait for it to close."
  uvx "$PKG" --login
fi

if command -v sbx >/dev/null 2>&1; then
  sbx policy allow network "localhost:$PORT" || echo "Could not update the sandbox policy; run: sbx policy allow network localhost:$PORT" >&2
fi

echo "LinkedIn MCP on http://127.0.0.1:$PORT/mcp (Ctrl+C to stop)"
exec uvx "$PKG" --transport streamable-http --host 127.0.0.1 --port "$PORT" --path /mcp --tool-timeout 300
