"""Read-only database connections: SQLite (built in), PostgreSQL and MySQL (optional extras).

Every query runs on a fresh connection that the database itself keeps read-only, so the
parser check in `guard.py` is never the only lock:

* SQLite: opened with `mode=ro`, `PRAGMA query_only=ON`, and an authorizer that denies
  ATTACH; the timeout is a progress handler that interrupts the statement.
* PostgreSQL (`pip install "mcp-suite[postgres]"`): a `READ ONLY` transaction with a
  transaction-local `statement_timeout`, always rolled back.
* MySQL (`pip install "mcp-suite[mysql]"`): `START TRANSACTION READ ONLY` with
  `MAX_EXECUTION_TIME`, always rolled back.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import unquote, urlsplit

Params = Sequence[Any] | dict[str, Any] | None


class QueryError(RuntimeError):
    """The database refused or failed the query; the message is safe to show the caller."""


@dataclass
class ResultSet:
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool


class Backend(Protocol):
    dialect: str
    explain_prefix: str

    def list_tables(self) -> list[dict[str, Any]]: ...

    def describe(self, table: str) -> list[dict[str, Any]]: ...

    def execute(self, sql: str, params: Params, max_rows: int, timeout_s: float) -> ResultSet: ...


def cell(value: Any) -> Any:
    """A JSON-safe form of one result cell."""
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, bytes | bytearray | memoryview):
        return f"<{len(bytes(value))} bytes>"
    return str(value)  # Decimal, datetime, UUID, ...


def fetch(cursor: Any, max_rows: int) -> ResultSet:
    """Read at most `max_rows` rows from an executed DB-API cursor."""
    columns = [d[0] for d in cursor.description or []]
    rows = [[cell(v) for v in row] for row in cursor.fetchmany(max_rows + 1)]
    return ResultSet(columns, rows[:max_rows], truncated=len(rows) > max_rows)


# ---------------------------------------------------------------- SQLite
def _deny_attach(action: int, *_: object) -> int:
    return sqlite3.SQLITE_DENY if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH) else 0


class SQLiteBackend:
    dialect = "sqlite"
    explain_prefix = "EXPLAIN QUERY PLAN "

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser().resolve()
        if not self.path.is_file():
            raise QueryError(f"no SQLite database at {self.path}")
        self.uri = f"{self.path.as_uri()}?mode=ro"

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.uri, uri=True, timeout=5.0, check_same_thread=False)
        conn.execute("PRAGMA query_only=ON")
        conn.set_authorizer(_deny_attach)
        return conn

    def execute(self, sql: str, params: Params, max_rows: int, timeout_s: float) -> ResultSet:
        conn = self._connect()
        deadline = time.monotonic() + timeout_s
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        try:
            return fetch(conn.execute(sql, params or ()), max_rows)
        except sqlite3.Error as exc:
            if str(exc) == "interrupted":
                raise QueryError(f"query exceeded the {timeout_s:g}s timeout") from None
            raise QueryError(f"SQLite error: {exc}") from None
        finally:
            conn.close()

    def list_tables(self) -> list[dict[str, Any]]:
        rs = self.execute(
            "SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view') "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name",
            None,
            100_000,
            10.0,
        )
        return [{"name": name, "type": kind} for name, kind in rs.rows]

    def describe(self, table: str) -> list[dict[str, Any]]:
        rs = self.execute(
            'SELECT name, type, "notnull", pk FROM pragma_table_info(?)', [table], 10_000, 10.0
        )
        return [
            {"name": n, "type": t, "nullable": not notnull, "primary_key": bool(pk)}
            for n, t, notnull, pk in rs.rows
        ]


# ---------------------------------------------------------------- PostgreSQL / MySQL
_INFO_TABLES = (
    "SELECT table_name, CASE table_type WHEN 'VIEW' THEN 'view' ELSE 'table' END "
    "FROM information_schema.tables WHERE table_schema = {schema} ORDER BY table_name"
)
_INFO_COLUMNS = (
    "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
    "WHERE table_schema = {schema} AND table_name = %s ORDER BY ordinal_position"
)


class _ServerBackend:
    """Shared flow for client/server databases: read-only transaction, fetch, roll back."""

    schema_expr = ""
    explain_prefix = "EXPLAIN "

    def _connect(self, timeout_s: float) -> Any:
        raise NotImplementedError

    def _errors(self) -> tuple[type[BaseException], ...]:
        raise NotImplementedError

    def execute(self, sql: str, params: Params, max_rows: int, timeout_s: float) -> ResultSet:
        try:
            conn = self._connect(timeout_s)
        except self._errors() as exc:
            raise QueryError(f"could not connect: {exc}") from None
        try:
            cur = conn.cursor()
            cur.execute(sql, params)
            return fetch(cur, max_rows)
        except self._errors() as exc:
            raise QueryError(f"database error: {exc}".strip()) from None
        finally:
            conn.rollback()
            conn.close()

    def list_tables(self) -> list[dict[str, Any]]:
        rs = self.execute(_INFO_TABLES.format(schema=self.schema_expr), None, 100_000, 10.0)
        return [{"name": name, "type": kind} for name, kind in rs.rows]

    def describe(self, table: str) -> list[dict[str, Any]]:
        rs = self.execute(_INFO_COLUMNS.format(schema=self.schema_expr), [table], 10_000, 10.0)
        return [
            {"name": n, "type": t, "nullable": nullable == "YES", "primary_key": None}
            for n, t, nullable in rs.rows
        ]


class PostgresBackend(_ServerBackend):
    dialect = "postgres"
    schema_expr = "current_schema()"

    def __init__(self, dsn: str) -> None:
        try:
            import psycopg
        except ImportError:
            raise QueryError('PostgreSQL needs: pip install "mcp-suite[postgres]"') from None
        self.psycopg: Any = psycopg
        self.dsn = dsn

    def _errors(self) -> tuple[type[BaseException], ...]:
        return (self.psycopg.Error,)

    def _connect(self, timeout_s: float) -> Any:
        conn = self.psycopg.connect(self.dsn, autocommit=False, connect_timeout=10)
        conn.read_only = True  # the transaction psycopg opens is BEGIN READ ONLY
        conn.execute(
            "SELECT set_config('statement_timeout', %s, true)", [f"{int(timeout_s * 1000)}"]
        )
        return conn


class MySQLBackend(_ServerBackend):
    dialect = "mysql"
    schema_expr = "DATABASE()"

    def __init__(self, dsn: str) -> None:
        try:
            import pymysql
        except ImportError:
            raise QueryError('MySQL needs: pip install "mcp-suite[mysql]"') from None
        self.pymysql: Any = pymysql
        url = urlsplit(dsn)
        self.kwargs = {
            "host": url.hostname or "127.0.0.1",
            "port": url.port or 3306,
            "user": unquote(url.username or ""),
            "password": unquote(url.password or ""),
            "database": url.path.lstrip("/") or None,
            "connect_timeout": 10,
            "autocommit": False,
        }

    def _errors(self) -> tuple[type[BaseException], ...]:
        return (self.pymysql.Error,)

    def _connect(self, timeout_s: float) -> Any:
        conn = self.pymysql.connect(**self.kwargs)
        cur = conn.cursor()
        cur.execute("SET SESSION MAX_EXECUTION_TIME = %s", [int(timeout_s * 1000)])
        cur.execute("START TRANSACTION READ ONLY")
        return conn


def open_backend(dsn: str) -> Backend:
    """`postgresql://...`, `mysql://...`, `sqlite:///path` or a plain file path."""
    scheme = dsn.split("://", 1)[0].lower() if "://" in dsn else "sqlite"
    if scheme in ("postgres", "postgresql"):
        return PostgresBackend(dsn)
    if scheme in ("mysql", "mysql+pymysql"):
        return MySQLBackend(dsn)
    if scheme == "sqlite":
        return SQLiteBackend(dsn.removeprefix("sqlite://") if "://" in dsn else dsn)
    raise QueryError(f"unsupported database URL scheme {scheme!r}")
