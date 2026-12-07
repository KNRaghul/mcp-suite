"""CLI: python -m mcp_suite.servers.privacy_handoff --mode cloud|local [--db PATH] [transport flags]"""

from __future__ import annotations

import argparse
import os
import sys

from mcp_suite.servers.privacy_handoff.crypto import CipherError, cipher_from_key
from mcp_suite.servers.privacy_handoff.server import build_server
from mcp_suite.servers.privacy_handoff.store import HandoffStore
from mcp_suite.shared.db import default_data_dir
from mcp_suite.shared.log import configure_logging, get_logger
from mcp_suite.shared.transport import add_transport_args, is_loopback, serve

log = get_logger("privacy_handoff")


def main(argv: list[str] | None = None) -> None:
    """Entry point for `mcp-privacy-handoff`."""
    parser = argparse.ArgumentParser(
        prog="mcp-privacy-handoff",
        description="Tiered-privacy cross-LLM handoff bridge (shared SQLite working memory).",
    )
    add_transport_args(parser, default_port=8102)
    parser.add_argument(
        "--mode",
        choices=["cloud", "local"],
        default=os.environ.get("HANDOFF_MODE", "cloud"),
        help="cloud (default, redacted) for Claude; local (unredacted) for Ollama/Python.",
    )
    parser.add_argument(
        "--db",
        default=os.environ.get("HANDOFF_DB") or str(default_data_dir() / "handoff.db"),
        help="SQLite path shared by the cloud and local processes.",
    )
    parser.add_argument(
        "--scrub-variants",
        action="store_true",
        default=os.environ.get("HANDOFF_SCRUB_VARIANTS", "") in ("1", "true", "yes"),
        help="Also scrub shorter host forms (db-prod-01.corp.internal -> db-prod-01).",
    )
    parser.add_argument(
        "--audit",
        action="store_true",
        default=os.environ.get("HANDOFF_AUDIT", "") in ("1", "true", "yes"),
        help="Record every tool call in the audit_log table (read it with get_audit_log).",
    )
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if args.mode not in ("cloud", "local"):
        parser.error(f"invalid HANDOFF_MODE {args.mode!r}")
    if (
        args.mode == "local"
        and args.transport == "streamable-http"
        and not is_loopback(args.host)
        and not args.auth_token
    ):
        parser.error(
            "local mode serves unredacted values and resolve_token; refusing to bind "
            f"non-loopback host {args.host!r} without --auth-token / MCP_AUTH_TOKEN"
        )
    configure_logging(args.log_level)
    try:
        # Encryption key comes from the environment only (never argv, which `ps` shows).
        cipher = cipher_from_key(os.environ.get("HANDOFF_KEY") or None)
        store = HandoffStore(
            args.db, cipher=cipher, scrub_variants=args.scrub_variants, audit=args.audit
        )
    except CipherError as exc:
        log.error("%s", exc)
        raise SystemExit(2) from None
    log.info(
        "handoff db %s (encryption: %s, audit: %s)",
        args.db,
        cipher.name,
        "on" if args.audit else "off",
    )
    serve(build_server(store, args.mode), args)


if __name__ == "__main__":
    main()
