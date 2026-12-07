#!/bin/sh
# Run the requested server over streamable HTTP on all interfaces, at its default port.
# Extra arguments are passed through: `docker run mcp-suite mcp-privacy-handoff --mode local`.
set -eu
cmd="${1:-mcp-local-batch}"
[ "$#" -gt 0 ] && shift
case "$cmd" in
  mcp-auto-healer)     port=8101 ;;
  mcp-privacy-handoff) port=8102 ;;
  mcp-local-batch)     port=8103 ;;
  mcp-sql-guard)       port=8104 ;;
  *) exec "$cmd" "$@" ;;   # anything else (e.g. sh) runs as-is
esac
exec "$cmd" --transport streamable-http --host 0.0.0.0 --port "${PORT:-$port}" "$@"
