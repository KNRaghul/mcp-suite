"""Offline key management for the privacy handoff database.

    mcp-handoff-keytool rotate  [--db PATH]   HANDOFF_KEY=<current>  HANDOFF_NEW_KEY=<new>
    mcp-handoff-keytool encrypt [--db PATH]   (HANDOFF_KEY unset)    HANDOFF_NEW_KEY=<new>

`rotate` moves an encrypted database to a new Fernet key; `encrypt` migrates a plaintext
(v0.1 / v0.2) database to encrypted mode. Both re-encrypt goals, item values, token values
and aliases, and recompute every lookup digest, inside one SQLite transaction: the database
ends up entirely on the new key or unchanged.

Stop both handoff servers (cloud and local) first. A server left running notices the
changed key and refuses further writes until it is restarted with the new key.
Keys are read from the environment only, never from argv (which `ps` shows). Take a backup
first if you want one: `sqlite3 handoff.db ".backup handoff.db.bak"`.
"""

from __future__ import annotations

import argparse
import os
import sys

from mcp_suite.servers.privacy_handoff.crypto import CipherError, FernetCipher, PlainCipher
from mcp_suite.servers.privacy_handoff.store import HandoffStore
from mcp_suite.shared.db import default_data_dir
from mcp_suite.shared.log import configure_logging, get_logger

log = get_logger("privacy_handoff.keytool")


def run(command: str, db: str, env: dict[str, str]) -> dict[str, int]:
    """Execute `rotate` or `encrypt` on `db`; raises CipherError with a clear message."""
    current = env.get("HANDOFF_KEY") or None
    new = env.get("HANDOFF_NEW_KEY") or None
    if not new:
        raise CipherError("set HANDOFF_NEW_KEY to the new Fernet key")
    if command == "rotate":
        if not current:
            raise CipherError("rotate needs HANDOFF_KEY (the current key) as well")
        if current == new:
            raise CipherError("HANDOFF_NEW_KEY is the same as HANDOFF_KEY")
        store = HandoffStore(db, cipher=FernetCipher(current))
    else:
        if current:
            raise CipherError("encrypt migrates a plaintext database; unset HANDOFF_KEY")
        store = HandoffStore(db, cipher=PlainCipher())
    try:
        return store.reencrypt(FernetCipher(new))
    finally:
        store.db.close()


def main(argv: list[str] | None = None) -> None:
    """Entry point for `mcp-handoff-keytool`."""
    parser = argparse.ArgumentParser(
        prog="mcp-handoff-keytool",
        description="Rotate the handoff DB key, or encrypt a plaintext handoff DB (offline).",
    )
    parser.add_argument("command", choices=["rotate", "encrypt"])
    parser.add_argument(
        "--db",
        default=os.environ.get("HANDOFF_DB") or str(default_data_dir() / "handoff.db"),
        help="Handoff SQLite path (default: $HANDOFF_DB or the suite data dir).",
    )
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    configure_logging(None)
    if not os.path.exists(args.db):
        log.error("no database at %s", args.db)
        raise SystemExit(2)
    try:
        counts = run(args.command, args.db, dict(os.environ))
    except CipherError as exc:
        log.error("%s", exc)
        raise SystemExit(2) from None
    log.info(
        "%s done for %s: re-encrypted %s. Restart both servers with HANDOFF_KEY=<new key>.",
        args.command,
        args.db,
        ", ".join(f"{n} {table}" for table, n in counts.items()),
    )


if __name__ == "__main__":
    main()
