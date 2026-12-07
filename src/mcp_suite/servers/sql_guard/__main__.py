"""CLI: python -m mcp_suite.servers.sql_guard --dsn PATH_OR_URL [--max-rows N] [--timeout S] [transport flags]"""

from __future__ import annotations

import argparse
import os
import sys

from mcp_suite.servers.sql_guard.backends import QueryError, open_backend
from mcp_suite.servers.sql_guard.server import GuardConfig, build_server
from mcp_suite.shared.log import configure_logging, get_logger
from mcp_suite.shared.transport import add_transport_args, serve

log = get_logger("sql_guard")


def main(argv: list[str] | None = None) -> None:
    """Entry point for `mcp-sql-guard`."""
    parser = argparse.ArgumentParser(
        prog="mcp-sql-guard",
        description="Read-only, PII-redacting SQL access for LLM agents.",
    )
    add_transport_args(parser, default_port=8104)
    parser.add_argument(
        "--dsn",
        default=os.environ.get("SQL_GUARD_DSN"),
        help="SQLite file path or sqlite:///path, postgresql://..., mysql://... "
        "(env SQL_GUARD_DSN). Prefer the env var for URLs with passwords.",
    )
    parser.add_argument("--max-rows", type=int, default=1000, help="Hard cap on rows per query.")
    parser.add_argument("--timeout", type=float, default=10.0, help="Seconds per query.")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if not args.dsn:
        parser.error("set --dsn or SQL_GUARD_DSN")
    try:
        backend = open_backend(args.dsn)
    except QueryError as exc:
        configure_logging(args.log_level)
        log.error("%s", exc)
        raise SystemExit(2) from None
    cfg = GuardConfig(max_rows=args.max_rows, timeout_s=args.timeout)
    serve(build_server(backend, cfg), args)


if __name__ == "__main__":
    main()
