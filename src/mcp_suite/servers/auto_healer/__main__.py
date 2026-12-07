"""CLI: python -m mcp_suite.servers.auto_healer [options] -- <upstream command> [upstream args...]

Examples:
    python -m mcp_suite.servers.auto_healer -- python examples/dummy_upstream_server.py
    python -m mcp_suite.servers.auto_healer --model-id qwen3:4b --transport streamable-http --port 8101 \\
        -- npx -y @modelcontextprotocol/server-filesystem /tmp
"""

from __future__ import annotations

import argparse
import os
import shlex
import sys
from pathlib import Path

from mcp_suite.servers.auto_healer.proxy import HealerConfig, build_server
from mcp_suite.shared.db import default_data_dir
from mcp_suite.shared.transport import add_transport_args, serve


def parse_args(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    """Split argv at `--`: proxy options before it, the upstream command after it."""
    if "--" in argv:
        split = argv.index("--")
        own, upstream = argv[:split], argv[split + 1 :]
    else:
        own, upstream = argv, []
    parser = argparse.ArgumentParser(
        prog="mcp-auto-healer",
        description="Deterministic tool-call auto-healer proxy for any stdio MCP server.",
    )
    add_transport_args(parser, default_port=8101)
    parser.add_argument(
        "--upstream",
        default=os.environ.get("HEALER_UPSTREAM"),
        help="Upstream command as one shell-quoted string (alternative to `-- cmd args`).",
    )
    parser.add_argument("--upstream-cwd", default=None, help="Working directory for the upstream.")
    parser.add_argument(
        "--upstream-env",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Extra environment variable for the upstream (repeatable).",
    )
    parser.add_argument(
        "--db",
        default=os.environ.get("HEALER_DB") or str(default_data_dir() / "auto_healer.db"),
        help="SQLite telemetry path.",
    )
    parser.add_argument(
        "--model-id",
        default=os.environ.get("HEALER_MODEL_ID"),
        help="Model label recorded in telemetry (overridable per call via _meta.model_id).",
    )
    parser.add_argument(
        "--fuzzy-cutoff",
        type=float,
        default=0.75,
        help="difflib similarity required for a fuzzy key/tool-name repair (0-1).",
    )
    parser.add_argument(
        "--no-local-validation",
        action="store_true",
        help="Skip jsonschema pre-validation of healed arguments; let the upstream decide.",
    )
    parser.add_argument(
        "--telemetry-days",
        type=float,
        default=float(os.environ["HEALER_TELEMETRY_DAYS"])
        if os.environ.get("HEALER_TELEMETRY_DAYS")
        else None,
        help="Delete telemetry rows older than this many days (default: keep everything).",
    )
    parser.add_argument(
        "--restart-timeout",
        type=float,
        default=30.0,
        help="Seconds to wait for a crashed upstream to come back.",
    )
    parser.add_argument(
        "--max-restarts",
        type=int,
        default=5,
        help="Circuit breaker: restarts allowed within --restart-window before failing fast "
        "(0 disables the breaker).",
    )
    parser.add_argument(
        "--restart-window",
        type=float,
        default=60.0,
        help="Circuit breaker window in seconds; an open breaker also stays open this long.",
    )
    args = parser.parse_args(own)
    if not upstream and args.upstream:
        upstream = shlex.split(args.upstream)
    if not upstream:
        parser.error("no upstream server given; use `-- <command> [args]` or --upstream")
    return args, upstream


def main(argv: list[str] | None = None) -> None:
    """Entry point for `mcp-auto-healer`."""
    args, upstream = parse_args(sys.argv[1:] if argv is None else argv)
    env = dict(item.split("=", 1) for item in args.upstream_env if "=" in item)
    config = HealerConfig(
        upstream_command=upstream[0],
        upstream_args=upstream[1:],
        upstream_env=env,
        upstream_cwd=args.upstream_cwd,
        db_path=Path(args.db),
        model_id=args.model_id,
        fuzzy_cutoff=args.fuzzy_cutoff,
        local_validation=not args.no_local_validation,
        telemetry_days=args.telemetry_days,
        restart_timeout_s=args.restart_timeout,
        max_restarts=args.max_restarts,
        restart_window_s=args.restart_window,
    )
    serve(build_server(config), args)


if __name__ == "__main__":
    main()
