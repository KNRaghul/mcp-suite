"""Small SQLite helper shared by the servers.

Design points:
- WAL journal + busy timeout, so a cloud-mode and a local-mode process can share one file.
- Autocommit connection with explicit `BEGIN IMMEDIATE` transactions: writers take the
  write lock up front, which makes read-modify-write sequences (token counters) race-free
  across processes.
- One connection per store guarded by a lock; MCP handlers are short and local.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

SQLParams = Sequence[Any] | dict[str, Any]


def default_data_dir() -> Path:
    """Directory for databases and artifacts: $MCP_SUITE_HOME or $XDG_DATA_HOME/mcp-suite."""
    explicit = os.environ.get("MCP_SUITE_HOME")
    if explicit:
        return Path(explicit).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(xdg).expanduser() / "mcp-suite"


class SQLiteStore:
    """A thread-safe SQLite connection with schema bootstrap and transaction helper."""

    def __init__(self, path: str | Path, schema: str) -> None:
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self.path, check_same_thread=False, isolation_level=None, timeout=10.0
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=10000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        with self._lock:
            self._conn.executescript(schema)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run a block inside `BEGIN IMMEDIATE ... COMMIT`, rolling back on error."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def query(self, sql: str, params: SQLParams = ()) -> list[sqlite3.Row]:
        """Run a read query and return all rows."""
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def query_one(self, sql: str, params: SQLParams = ()) -> sqlite3.Row | None:
        """Run a read query and return the first row, or None."""
        with self._lock:
            row: sqlite3.Row | None = self._conn.execute(sql, params).fetchone()
            return row

    def execute(self, sql: str, params: SQLParams = ()) -> int:
        """Run a single write statement in its own transaction; return lastrowid."""
        with self.transaction() as conn:
            return conn.execute(sql, params).lastrowid or 0

    def close(self) -> None:
        """Close the underlying connection."""
        with self._lock:
            self._conn.close()
