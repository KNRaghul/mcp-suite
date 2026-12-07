"""Static SQL check: parse with sqlglot and allow one read-only statement only.

This is the first of two locks. The second is the connection itself, which is opened
read-only (see `backends.py`), so a statement that slips past the parser still cannot write.

Allowed: one SELECT, a set operation of SELECTs (UNION / INTERSECT / EXCEPT), either with a
WITH clause, optionally prefixed by EXPLAIN [QUERY PLAN]. Rejected anywhere in the tree:
DML/DDL (also inside a CTE), SELECT INTO, FOR UPDATE, PRAGMA, ATTACH/DETACH, transaction
control, statements sqlglot cannot model (parsed as a raw Command, e.g. VACUUM), and
functions that touch the file system, load code, sleep or signal other sessions.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

# sqlglot logs "falling back to parsing as a Command" warnings; the verdict already says why.
logging.getLogger("sqlglot").setLevel(logging.ERROR)

_EXPLAIN = re.compile(r"^\s*explain(\s+query\s+plan)?\s+", re.I)
# psycopg / pymysql placeholders (%s, %(name)s); parsed as '?' since sqlglot reads % as modulo.
_PYFORMAT = re.compile(r"%(\(\w+\))?s")

_FORBIDDEN_NODES: tuple[type[exp.Expression], ...] = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Merge,
    exp.Create,
    exp.Drop,
    exp.Alter,
    exp.TruncateTable,
    exp.Command,
    exp.Pragma,
    exp.Attach,
    exp.Detach,
    exp.Transaction,
    exp.Commit,
    exp.Rollback,
    exp.Set,
    exp.Use,
    exp.Into,
    exp.Lock,
    exp.Copy,
)

# Lower-case function names that read/write files, load code, sleep, or act on other sessions.
FORBIDDEN_FUNCTIONS = frozenset(
    {
        # SQLite
        "load_extension",
        "readfile",
        "writefile",
        "edit",
        "fts3_tokenizer",
        # PostgreSQL
        "pg_read_file",
        "pg_read_binary_file",
        "pg_ls_dir",
        "pg_stat_file",
        "lo_import",
        "lo_export",
        "lo_get",
        "pg_sleep",
        "pg_sleep_for",
        "pg_sleep_until",
        "pg_terminate_backend",
        "pg_cancel_backend",
        "pg_reload_conf",
        "set_config",
        "dblink",
        "dblink_exec",
        "nextval",
        "setval",
        "query_to_xml",
        # MySQL
        "load_file",
        "sleep",
        "benchmark",
        "get_lock",
        "release_lock",
    }
)


@dataclass
class Verdict:
    """Result of checking one SQL text."""

    ok: bool
    statement_type: str | None = None
    tables: list[str] = field(default_factory=list)
    reason: str | None = None
    fingerprint: str | None = None  # the statement with every literal replaced by '?'
    # Per output column, the source column names it reads (None when the list has a '*').
    sources: list[list[str]] | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "statement_type": self.statement_type,
            "tables": self.tables,
            "reason": self.reason,
        }


def _function_name(node: object) -> str | None:
    if isinstance(node, exp.Anonymous):
        return str(node.name).lower()
    if isinstance(node, exp.Func):
        return node.sql_name().lower()
    return None


def fingerprint(tree: exp.Expression, dialect: str) -> str:
    """The statement with literals blanked, so an audit trail never stores data values."""

    def blank(node: exp.Expression) -> exp.Expression:
        return exp.Placeholder() if isinstance(node, exp.Literal) else node

    return tree.transform(blank).sql(dialect=dialect, comments=False)


def strip_explain(sql: str) -> tuple[bool, str]:
    """(had an EXPLAIN [QUERY PLAN] prefix, the statement without it)."""
    match = _EXPLAIN.match(sql)
    return (True, sql[match.end() :]) if match else (False, sql)


def check_sql(sql: str, dialect: str = "sqlite") -> Verdict:
    """Return whether `sql` is one read-only statement, with the reason when it is not."""
    explain, body = strip_explain(sql)
    if dialect != "sqlite":
        body = _PYFORMAT.sub("?", body)
    try:
        statements = [s for s in sqlglot.parse(body, read=dialect) if s is not None]
    except SqlglotError as exc:
        first = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        return Verdict(False, reason=f"could not parse the SQL: {first}")
    if len(statements) != 1:
        return Verdict(False, reason=f"exactly one statement is allowed, got {len(statements)}")
    tree = statements[0]
    kind = "EXPLAIN" if explain else type(tree).__name__.upper()
    if not isinstance(tree, exp.Select | exp.SetOperation):
        what = tree.key.upper() if not isinstance(tree, exp.Command) else str(tree.this).upper()
        return Verdict(False, kind, reason=f"only SELECT queries are allowed, not {what}")
    for node in tree.walk():
        if isinstance(node, _FORBIDDEN_NODES):
            label = "SELECT INTO" if isinstance(node, exp.Into) else node.key.upper()
            if isinstance(node, exp.Lock):
                label = "FOR UPDATE/SHARE locking"
            return Verdict(False, kind, reason=f"{label} is not allowed in a read-only query")
        name = _function_name(node)
        if name in FORBIDDEN_FUNCTIONS:
            return Verdict(False, kind, reason=f"function {name}() is not allowed")
    ctes = {cte.alias_or_name for cte in tree.find_all(exp.CTE)}
    tables = sorted({t.name for t in tree.find_all(exp.Table) if t.name and t.name not in ctes})
    return Verdict(
        True,
        kind,
        tables,
        fingerprint=fingerprint(tree, dialect),
        sources=projection_sources(tree),
    )


def _select_sources(select: exp.Select) -> list[list[str]] | None:
    out: list[list[str]] = []
    for projection in select.expressions:
        star = projection.unalias()
        if isinstance(star, exp.Star) or (
            isinstance(star, exp.Column) and isinstance(star.this, exp.Star)
        ):
            return None  # 'SELECT *' / 't.*': output names are the real column names
        out.append(sorted({c.name for c in projection.find_all(exp.Column)}))
    return out


def projection_sources(tree: object) -> list[list[str]] | None:
    """Column names read by each output column, e.g. `upper(email) AS e` -> ['email'].

    For UNION / INTERSECT / EXCEPT, position i merges what every branch reads at position i.
    """
    if isinstance(tree, exp.Subquery):  # a parenthesized branch: (SELECT ...) UNION ...
        return projection_sources(tree.this)
    if isinstance(tree, exp.SetOperation):
        branches = [projection_sources(b) for b in (tree.left, tree.right)]
        if any(b is None for b in branches):
            return None
        left, right = (b or [] for b in branches)
        return [sorted({*a, *b}) for a, b in zip(left, right, strict=False)]
    return _select_sources(tree) if isinstance(tree, exp.Select) else None
