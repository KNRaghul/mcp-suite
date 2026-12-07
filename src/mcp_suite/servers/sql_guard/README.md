# MCP 4: Guarded Read-Only SQL

Lets an LLM agent explore and query a database without being able to change it, and with
personal data and credentials redacted before rows leave the server.

Every query passes three locks:

1. **Syntax tree check (`guard.py`).** The SQL is parsed with [sqlglot](https://github.com/tobymao/sqlglot).
   Exactly one statement is allowed, and it must be a `SELECT` or a set operation of selects
   (`UNION` / `INTERSECT` / `EXCEPT`), optionally with `WITH` and an `EXPLAIN [QUERY PLAN]`
   prefix. The whole tree is walked, so a write hidden in a CTE
   (`WITH d AS (DELETE … RETURNING *) SELECT …`) is caught. Rejected anywhere: DML, DDL,
   `SELECT INTO`, `FOR UPDATE`, `PRAGMA`, `ATTACH`/`DETACH`, transaction control, anything sqlglot
   can only parse as a raw command (`VACUUM`, `REPLACE`), and functions that read or write
   files, load code, sleep or act on other sessions (`load_extension`, `readfile`,
   `writefile`, `pg_read_file`, `pg_sleep`, `set_config`, `dblink`, `nextval`, `LOAD_FILE`,
   `SLEEP`, `BENCHMARK`, …).
2. **Read-only connection (`backends.py`).** A fresh connection per query that the database
   itself keeps read-only, so a statement that slipped past the parser still can't write:
   * SQLite: `mode=ro` URI, `PRAGMA query_only=ON`, and an authorizer that denies `ATTACH`.
   * PostgreSQL: `BEGIN READ ONLY` with a transaction-local `statement_timeout`, rolled back.
   * MySQL: `START TRANSACTION READ ONLY` with `MAX_EXECUTION_TIME`, rolled back.
3. **Limits.** A row cap (tool `max_rows`, never above the server's `--max-rows`) and a
   timeout (`--timeout`). On SQLite, a progress handler interrupts a runaway query.

Then **redaction** (`redact.py`) runs on every row:

* **By column.** An output column whose name, or any column it reads, looks like PII or a
  credential (`email`, `phone`, `ssn`, `password`, `token`, `api_key`, `address`, `dob`,
  `first_name`, `card_number`, `iban`, …) has every non-NULL cell replaced by `[REDACTED]`.
  `SELECT lower(email) AS contact` is redacted too, because `contact` reads `email`.
* **By value.** A text cell containing an email address, IP, internal hostname, API key, JWT,
  private key, `password=…`, a US SSN or a Luhn-valid card number becomes
  `[REDACTED:<KIND>]`. This reuses `privacy_handoff`'s secret scan.

## Tools

| Tool | Args | Returns |
|---|---|---|
| `list_tables` | (none) | `{dialect, tables: [{name, type: "table"\|"view"}]}` |
| `describe_table` | `table: str` (must be a name from `list_tables`) | `{table, columns: [{name, type, nullable, primary_key}], redacted_columns}` |
| `validate_query` | `sql: str` | `{ok, statement_type, tables, reason}`; the query isn't run |
| `run_query` | `sql: str`, `params: list \| object \| null`, `max_rows: int` (default 200) | `{columns, rows, row_count, truncated, max_rows, redacted_columns, redacted_cells, elapsed_ms}` |
| `explain_query` | `sql: str` | `{columns, plan}`: the database's plan, without running the query |
| `get_query_audit` | `limit: int` (1–1000, default 50) | `{entries: [{at, tool, ok, statement_type, fingerprint, tables, rows, truncated, redacted_cells, elapsed_ms, error}]}`, newest first |

Use `params` for values instead of pasting them into the SQL: a list for positional
placeholders (`?` in SQLite, `%s` in PostgreSQL/MySQL) or an object for named ones
(`:name` in SQLite, `%(name)s` in PostgreSQL/MySQL).

A rejected or failed query comes back as an `isError` result with one line, for example
`Query rejected: only SELECT queries are allowed, not DELETE` or
`query exceeded the 10s timeout`.

The audit trail is in memory (the last 1000 calls) and stores a **fingerprint**: the
statement with every literal replaced by `?` and comments removed, so data values typed into
the SQL are never kept.

## CLI

```text
mcp-sql-guard --dsn PATH_OR_URL [--max-rows 1000] [--timeout 10]
              [--transport stdio|streamable-http] [--host H] [--port 8104] [--auth-token T]
# --dsn: /path/to/file.db, sqlite:///path/to/file.db, postgresql://user@host/db, mysql://user@host/db
# env: SQL_GUARD_DSN (prefer it for URLs with passwords: argv is visible in `ps`), MCP_AUTH_TOKEN
```

PostgreSQL and MySQL need an extra: `pip install "mcp-suite[postgres]"` (psycopg 3) or
`pip install "mcp-suite[mysql]"` (PyMySQL). SQLite needs nothing.

## Claude Code

```bash
claude mcp add sql-guard -- /path/to/.venv/bin/mcp-sql-guard --dsn /path/to/shop.db
claude mcp add sql-guard -e SQL_GUARD_DSN=postgresql://reader:…@db.internal/shop \
  -- /path/to/.venv/bin/mcp-sql-guard
```

## Claude Desktop (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "sql-guard": {
      "command": "/path/to/.venv/bin/mcp-sql-guard",
      "args": ["--dsn", "/path/to/shop.db", "--max-rows", "500"]
    }
  }
}
```

## Caveats

* **Redaction is best effort.** Column names and value patterns catch the common leaks, but a
  value passed through a CTE or subquery alias that matches no value pattern (a street
  address, a phone number in a column called `x`) can get through. For hard guarantees, give
  the server a database user that can only see safe views, or a sanitized copy.
* Use a database account with only `SELECT` grants. The read-only transaction is the
  second lock, not a substitute for permissions.
* `SELECT` can still be expensive. The timeout and row cap bound one query, not the number
  of queries; put the server behind your usual rate limits if it is shared.
* The PostgreSQL and MySQL backends are covered by the parser tests and by code review; the
  automated end-to-end tests run against SQLite only.
* The audit trail lives in memory and is lost on restart.
