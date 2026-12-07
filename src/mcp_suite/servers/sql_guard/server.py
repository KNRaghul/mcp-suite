"""Guarded read-only SQL access for LLM agents (MCPServer tools).

Every query passes three locks before a row is returned: the sqlglot check (`guard.py`),
a connection the database keeps read-only (`backends.py`), and a row cap plus timeout.
Rows are then PII-redacted (`redact.py`). An in-memory audit trail records each call with
the SQL's literals blanked out, never the values.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from mcp_suite import __version__
from mcp_suite.servers.sql_guard.backends import Backend, Params, QueryError
from mcp_suite.servers.sql_guard.guard import Verdict, check_sql, strip_explain
from mcp_suite.servers.sql_guard.redact import redact_rows, sensitive_columns
from mcp_suite.shared.log import get_logger
from mcp_suite.shared.transport import STATIC_LIST_CACHE_HINTS

log = get_logger("sql_guard.server")


@dataclass
class GuardConfig:
    max_rows: int = 1000  # hard cap; a tool call may ask for fewer
    timeout_s: float = 10.0
    audit_size: int = 1000


SqlArg = Annotated[str, Field(description="One SELECT statement (WITH / UNION allowed).")]


def build_server(backend: Backend, cfg: GuardConfig | None = None) -> MCPServer[Any]:
    """Create the sql-guard server for one database."""
    cfg = cfg or GuardConfig()
    audit: deque[dict[str, Any]] = deque(maxlen=cfg.audit_size)
    server = MCPServer(
        "sql-guard",
        version=__version__,
        cache_hints=STATIC_LIST_CACHE_HINTS,
        instructions=(
            f"Read-only SQL access to one {backend.dialect} database. Only single SELECT "
            "statements run; results are capped, time-limited and PII-redacted. Start with "
            "list_tables and describe_table, check a query with validate_query, then run_query."
        ),
    )

    def record(tool: str, verdict: Verdict | None, **extra: Any) -> None:
        audit.append(
            {
                "at": datetime.now(UTC).isoformat(timespec="milliseconds"),
                "tool": tool,
                "ok": extra.pop("ok", verdict.ok if verdict else True),
                "statement_type": verdict.statement_type if verdict else None,
                "fingerprint": verdict.fingerprint if verdict else None,
                "tables": verdict.tables if verdict else [],
                **extra,
            }
        )

    def guarded(tool: str, sql: str) -> Verdict:
        verdict = check_sql(sql, backend.dialect)
        if not verdict.ok:
            record(tool, verdict, error=verdict.reason)
            log.info("%s rejected: %s", tool, verdict.reason)
            raise ToolError(f"Query rejected: {verdict.reason}")
        return verdict

    async def run(tool: str, verdict: Verdict, sql: str, params: Params, rows: int) -> Any:
        try:
            return await anyio.to_thread.run_sync(backend.execute, sql, params, rows, cfg.timeout_s)
        except QueryError as exc:
            record(tool, verdict, ok=False, error=str(exc))
            raise ToolError(str(exc)) from None

    async def tables() -> list[dict[str, Any]]:
        try:
            return await anyio.to_thread.run_sync(backend.list_tables)
        except QueryError as exc:
            raise ToolError(str(exc)) from None

    @server.tool()
    async def list_tables() -> dict[str, Any]:
        """List the tables and views in the database."""
        found = await tables()
        record("list_tables", None, rows=len(found))
        return {"dialect": backend.dialect, "tables": found}

    @server.tool()
    async def describe_table(
        table: Annotated[str, Field(description="A table or view name from list_tables.")],
    ) -> dict[str, Any]:
        """Columns of one table: name, type, nullable, primary key, and which columns are redacted."""
        known = [t["name"] for t in await tables()]
        if table not in known:
            raise ToolError(f"Unknown table {table!r}. Known tables: {', '.join(known)}")
        try:
            columns = await anyio.to_thread.run_sync(backend.describe, table)
        except QueryError as exc:
            raise ToolError(str(exc)) from None
        record("describe_table", None, tables=[table])
        return {
            "table": table,
            "columns": columns,
            "redacted_columns": sensitive_columns([c["name"] for c in columns], None),
        }

    @server.tool()
    def validate_query(sql: SqlArg) -> dict[str, Any]:
        """Check a query without running it: allowed or not, why, and which tables it reads."""
        verdict = check_sql(sql, backend.dialect)
        record("validate_query", verdict, error=verdict.reason)
        return verdict.as_dict()

    @server.tool()
    async def run_query(
        sql: SqlArg,
        params: Annotated[
            list[Any] | dict[str, Any] | None,
            Field(
                description="Bound parameters: a list for positional placeholders (? in "
                "SQLite, %s in PostgreSQL/MySQL) or an object for named ones."
            ),
        ] = None,
        max_rows: Annotated[int, Field(ge=1, le=100_000, description="Row limit.")] = 200,
    ) -> dict[str, Any]:
        """Run one read-only SELECT and return capped, PII-redacted rows."""
        verdict = guarded("run_query", sql)
        limit = min(max_rows, cfg.max_rows)
        started = time.monotonic()
        rs = await run("run_query", verdict, sql, params, limit)
        rows, redacted_columns, redacted_cells = redact_rows(rs.columns, rs.rows, verdict.sources)
        elapsed_ms = round((time.monotonic() - started) * 1000, 1)
        record(
            "run_query",
            verdict,
            rows=len(rows),
            truncated=rs.truncated,
            redacted_cells=redacted_cells,
            elapsed_ms=elapsed_ms,
        )
        return {
            "columns": rs.columns,
            "rows": rows,
            "row_count": len(rows),
            "truncated": rs.truncated,
            "max_rows": limit,
            "redacted_columns": redacted_columns,
            "redacted_cells": redacted_cells,
            "elapsed_ms": elapsed_ms,
        }

    @server.tool()
    async def explain_query(sql: SqlArg) -> dict[str, Any]:
        """Show the database's query plan for a SELECT without running it."""
        verdict = guarded("explain_query", sql)
        _, body = strip_explain(sql)  # the backend adds its own EXPLAIN prefix
        rs = await run("explain_query", verdict, backend.explain_prefix + body, None, 500)
        record("explain_query", verdict, rows=len(rs.rows))
        return {"columns": rs.columns, "plan": rs.rows}

    @server.tool()
    def get_query_audit(
        limit: Annotated[int, Field(ge=1, le=1000, description="Newest entries to return.")] = 50,
    ) -> dict[str, Any]:
        """Recent calls, newest first: tool, verdict, SQL with literals blanked, row counts."""
        return {"entries": list(reversed(audit))[:limit]}

    return server
