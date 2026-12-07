"""SQLite-backed task-state envelopes with tiered privacy and reversible tokenization.

Privacy model
-------------
* Every task item (and the goal) carries a tier: ``public`` or ``local_only``.
* When a ``local_only`` value is written, a deterministic token such as ``[HOST_1]`` is
  minted for it in ``token_map``. The same value (by SHA-256) always maps to the same
  token, across tasks and across processes. Tokens are minted on write, so reads are pure.
* Cloud rendering replaces each ``local_only`` value with its token **and** scrubs every
  known local-only value out of all public text (case-insensitive), so a secret that was
  pasted into a public fact is still never shown to the cloud model.
* Local rendering returns the real values and re-hydrates any tokens that appear in text
  (e.g. a cloud-authored next step "restart [HOST_1]").
* Secret scan: a value or goal written as ``public`` that, *after* known local-only values
  are scrubbed out, still looks sensitive (email, IP, internal hostname, API key, JWT,
  private key, ``password=...``) is stored as ``local_only`` instead, and the caller is told
  why (`find_sensitive`). Already-registered secrets therefore keep their context:
  "p99 on db-prod-01.corp.internal" stays public and renders as "p99 on [HOST_1]".
* Optional host variants (``scrub_variants=True``): minting ``db-prod-01.corp.internal``
  also registers ``db-prod-01`` and ``db-prod-01.corp`` as aliases of the same token.
* Optional encryption at rest (`crypto.py`): stored values are Fernet-encrypted and lookup
  digests become keyed HMACs.

`task_id`, section names, tiers, kinds and labels are metadata and are always visible.
"""

from __future__ import annotations

import re
import sqlite3
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, get_args

from mcp_suite.servers.privacy_handoff.crypto import (
    CHECK_PLAINTEXT,
    Cipher,
    CipherError,
    PlainCipher,
)
from mcp_suite.shared.db import SQLiteStore

Tier = Literal["public", "local_only"]
Section = Literal["verified_facts", "rejected_hypotheses", "git_diff_refs", "next_steps"]
Mode = Literal["cloud", "local"]
TaskStatus = Literal["open", "blocked", "done"]

SECTIONS: tuple[str, ...] = get_args(Section)
TOKEN_RE = re.compile(r"\[([A-Z][A-Z0-9_]{0,15})_(\d+)\]")
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
# Values shorter than this are only scrubbed at alphanumeric boundaries, so a 3-char secret
# like "abc" does not shred unrelated words; longer values are scrubbed anywhere.
SUBSTRING_SCRUB_MIN = 6

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id     TEXT PRIMARY KEY,
    goal        TEXT NOT NULL,
    goal_tier   TEXT NOT NULL CHECK (goal_tier IN ('public', 'local_only')),
    goal_token  TEXT,
    status      TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'blocked', 'done')),
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL,
    updated_by  TEXT
);
CREATE TABLE IF NOT EXISTS task_items (
    item_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL REFERENCES tasks (task_id) ON DELETE CASCADE,
    section     TEXT NOT NULL CHECK (section IN
                    ('verified_facts', 'rejected_hypotheses', 'git_diff_refs', 'next_steps')),
    value       TEXT NOT NULL,
    tier        TEXT NOT NULL CHECK (tier IN ('public', 'local_only')),
    kind        TEXT,
    label       TEXT,
    token       TEXT,
    source      TEXT,
    created_at  REAL NOT NULL,
    UNIQUE (task_id, section, value)
);
CREATE TABLE IF NOT EXISTS token_map (
    token       TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    value_hash  TEXT NOT NULL UNIQUE,
    value       TEXT NOT NULL,
    created_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS token_counters (
    kind        TEXT PRIMARY KEY,
    last_n      INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS token_aliases (
    alias_hash  TEXT PRIMARY KEY,
    alias       TEXT NOT NULL,
    token       TEXT NOT NULL REFERENCES token_map (token),
    created_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ts              REAL NOT NULL,
    mode            TEXT NOT NULL,
    action          TEXT NOT NULL,
    task_id         TEXT,
    item_id         INTEGER,
    auto_upgraded   INTEGER NOT NULL DEFAULT 0,
    detail          TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_task ON audit_log (task_id, id);
CREATE TABLE IF NOT EXISTS handoff_meta (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL
);
"""

# Patterns that make a "public" value get stored as local_only instead: (kind, reason, regex).
_OCTET = r"(?:25[0-5]|2[0-4]\d|1?\d?\d)"
SENSITIVE_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("SECRET", "private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("SECRET", "AWS access key id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("SECRET", "API key (sk-...)", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("SECRET", "GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_\w{30,})")),
    ("SECRET", "Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    (
        "SECRET",
        "JWT",
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    ),
    (
        "SECRET",
        "credential assignment",
        re.compile(
            r"(?i)\b(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token)"
            r"\b\s*[:=]\s*\S{4,}"
        ),
    ),
    (
        "SECRET",
        "URL with embedded credentials",
        re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s/:@]+:[^\s/@]+@", re.I),
    ),
    ("EMAIL", "email address", re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")),
    ("HOST", "IP address", re.compile(rf"(?<![\d.]){_OCTET}(?:\.{_OCTET}){{3}}(?![\d.])")),
    (
        "HOST",
        "internal hostname",
        re.compile(
            r"(?i)\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:internal|corp|local|lan|intranet|intra|private)\b"
        ),
    ),
)
# First labels too generic to scrub on their own when expanding host variants.
_GENERIC_LABELS = frozenset(
    [
        "www",
        "api",
        "app",
        "web",
        "mail",
        "smtp",
        "imap",
        "ftp",
        "ns",
        "ns1",
        "ns2",
        "dns",
        "vpn",
        "proxy",
        "gateway",
        "server",
        "host",
        "node",
        "db",
        "prod",
        "dev",
        "test",
        "stage",
        "staging",
        "qa",
        "uat",
        "localhost",
        "admin",
        "portal",
        "cdn",
        "static",
    ]
)

_EMAIL = re.compile(r"^[\w.+-]+@[\w-]+(\.[\w-]+)+$")
_URL = re.compile(r"^[a-z][a-z0-9+.-]*://", re.I)
_IPV4 = re.compile(r"^\d{1,3}(\.\d{1,3}){3}(:\d+)?$")
_HOST = re.compile(r"^(?=.*[a-z])[a-z0-9-]+(\.[a-z0-9-]+)+(:\d+)?$", re.I)
_PATH = re.compile(r"^(~|/|[A-Za-z]:\\|\./|\.\./)")
_TABLE = re.compile(r"^[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*$", re.I)


class HandoffError(ValueError):
    """A caller error with an actionable message (unknown task, bad id, ...)."""


def detect_kind(value: str) -> str:
    """Guess a token label for a local-only value. Explicit `kind` always wins."""
    v = value.strip()
    if _EMAIL.match(v):
        return "EMAIL"
    if _URL.match(v):
        return "URL"
    if _IPV4.match(v):
        return "HOST"
    if _TABLE.match(v) and "_" in v:
        return "TABLE"
    if _HOST.match(v):
        return "HOST"
    if _PATH.match(v):
        return "PATH"
    return "SECRET"


def sanitize_kind(kind: str | None, value: str) -> str:
    """Normalize a caller-supplied kind to `[A-Z][A-Z0-9_]{0,15}`, else auto-detect."""
    if kind:
        cleaned = re.sub(r"[^A-Z0-9_]", "", kind.upper().replace("-", "_").replace(" ", "_"))
        cleaned = cleaned.lstrip("0123456789_")[:16].rstrip("_")
        if cleaned:
            return cleaned
    return detect_kind(value)


def find_sensitive(text: str) -> tuple[str, str] | None:
    """Return (kind, reason) for the first sensitive-looking pattern in `text`, else None."""
    for kind, reason, pattern in SENSITIVE_PATTERNS:
        if pattern.search(text):
            return kind, reason
    return None


def host_variants(value: str) -> list[str]:
    """Shorter forms of a hostname/URL host to scrub too: a.b.c.d -> a, a.b, a.b.c.

    Variants shorter than 4 characters or made of one generic label ("db", "api") are
    skipped, so the scrubber does not shred ordinary words.
    """
    host = value.strip()
    if _URL.match(host):
        host = re.sub(r"^[a-z][a-z0-9+.-]*://", "", host, flags=re.I).split("/", 1)[0]
        host = host.rsplit("@", 1)[-1]
    host = re.sub(r":\d+$", "", host)
    if _IPV4.match(host) or not _HOST.match(host):
        return []
    labels = host.split(".")
    variants = []
    for i in range(1, len(labels)):
        candidate = ".".join(labels[:i])
        if len(candidate) < 4 or (i == 1 and candidate.casefold() in _GENERIC_LABELS):
            continue
        variants.append(candidate)
    if host != value.strip():
        variants.append(host)
    return variants


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


class HandoffStore:
    """Persistence, tokenization and mode-aware rendering for task envelopes."""

    def __init__(
        self,
        path: str | Path,
        cipher: Cipher | None = None,
        scrub_variants: bool = False,
        audit: bool = False,
    ) -> None:
        self.db = SQLiteStore(path, _SCHEMA)
        self.cipher: Cipher = cipher or PlainCipher()
        self.scrub_variants = scrub_variants
        self.audit_enabled = audit
        self._scrub_cache: tuple[int, re.Pattern[str] | None, dict[str, str]] = (-1, None, {})
        self._migrate()
        self._check_cipher()
        self._key_check = self._read_key_check()

    # ------------------------------------------------------------------ setup
    def _migrate(self) -> None:
        """Add columns introduced after v0.1 (idempotent)."""
        columns = {r["name"] for r in self.db.query("PRAGMA table_info(task_items)")}
        with self.db.transaction() as conn:
            if "value_hash" not in columns:
                conn.execute("ALTER TABLE task_items ADD COLUMN value_hash TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_task_items_hash"
                " ON task_items (task_id, section, value_hash)"
            )

    def _check_cipher(self) -> None:
        """Bind the database to one cipher; refuse a wrong key or a mode mismatch."""
        with self.db.transaction() as conn:
            row = conn.execute("SELECT value FROM handoff_meta WHERE key = 'encryption'").fetchone()
            if row is None:
                has_data = conn.execute(
                    "SELECT EXISTS (SELECT 1 FROM tasks) OR EXISTS (SELECT 1 FROM token_map)"
                ).fetchone()[0]
                if has_data and self.cipher.name != "none":
                    raise CipherError(
                        f"{self.db.path} already holds unencrypted data; use a new database "
                        "file for encryption (unset HANDOFF_KEY to keep using this one)"
                    )
                conn.execute(
                    "INSERT INTO handoff_meta (key, value) VALUES ('encryption', ?)",
                    (self.cipher.name,),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO handoff_meta (key, value) VALUES ('key_check', ?)",
                    (self.cipher.encrypt(CHECK_PLAINTEXT),),
                )
                if self.cipher.name == "none":  # backfill digests for v0.1 rows
                    for item in conn.execute(
                        "SELECT item_id, value FROM task_items WHERE value_hash IS NULL"
                    ).fetchall():
                        conn.execute(
                            "UPDATE task_items SET value_hash = ? WHERE item_id = ?",
                            (self.cipher.digest(item["value"]), item["item_id"]),
                        )
                return
            if row["value"] != self.cipher.name:
                hint = (
                    "set HANDOFF_KEY to the key it was created with"
                    if row["value"] != "none"
                    else "unset HANDOFF_KEY"
                )
                raise CipherError(
                    f"{self.db.path} was created with encryption={row['value']!r}; {hint}"
                )
            check = conn.execute(
                "SELECT value FROM handoff_meta WHERE key = 'key_check'"
            ).fetchone()
            if check is not None and self.cipher.decrypt(check["value"]) != CHECK_PLAINTEXT:
                raise CipherError(f"wrong HANDOFF_KEY for {self.db.path}")

    def _read_key_check(self) -> str | None:
        row = self.db.query_one("SELECT value FROM handoff_meta WHERE key = 'key_check'")
        return None if row is None else str(row["value"])

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """A write transaction that refuses to run if the key was rotated under this process."""
        with self.db.transaction() as conn:
            row = conn.execute("SELECT value FROM handoff_meta WHERE key = 'key_check'").fetchone()
            if (None if row is None else str(row["value"])) != self._key_check:
                raise CipherError(
                    f"the encryption key of {self.db.path} was changed while this server was "
                    "running; restart it with the new HANDOFF_KEY"
                )
            yield conn

    # ------------------------------------------------------------------ audit trail
    def record_audit(
        self,
        *,
        mode: Mode,
        action: str,
        task_id: str | None = None,
        item_id: int | None = None,
        auto_upgraded: bool = False,
        detail: str | None = None,
    ) -> None:
        """Append one audit row (ids and tiers only, never values). No-op unless enabled."""
        if not self.audit_enabled:
            return
        self.db.execute(
            "INSERT INTO audit_log (ts, mode, action, task_id, item_id, auto_upgraded, detail)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (time.time(), mode, action, task_id, item_id, int(auto_upgraded), detail),
        )

    def task_exists(self, task_id: str) -> bool:
        """Whether a task with this id is stored."""
        return self.db.query_one("SELECT 1 FROM tasks WHERE task_id = ?", (task_id,)) is not None

    def audit_log(self, task_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """Most recent audit rows first, optionally for one task."""
        where, params = ("WHERE task_id = ?", (task_id, limit)) if task_id else ("", (limit,))
        rows = self.db.query(
            f"SELECT * FROM audit_log {where} ORDER BY id DESC LIMIT ?",
            params,
        )
        return [
            {
                "id": r["id"],
                "at": _iso(r["ts"]),
                "mode": r["mode"],
                "action": r["action"],
                "task_id": r["task_id"],
                "item_id": r["item_id"],
                "auto_upgraded": bool(r["auto_upgraded"]),
                "detail": r["detail"],
            }
            for r in rows
        ]

    def reencrypt(self, new_cipher: Cipher) -> dict[str, int]:
        """Re-encrypt every stored value (and recompute every digest) under `new_cipher`.

        One `BEGIN IMMEDIATE` transaction: either the whole database moves to the new key or
        nothing changes. Used offline by `mcp-handoff-keytool` (rotate / encrypt); running
        servers notice the changed key check and refuse further writes until restarted.
        """
        old = self.cipher
        counts = {"tasks": 0, "task_items": 0, "token_map": 0, "token_aliases": 0}
        with self._write() as conn:
            for r in conn.execute("SELECT task_id, goal FROM tasks").fetchall():
                goal = new_cipher.encrypt(old.decrypt(r["goal"]))
                conn.execute("UPDATE tasks SET goal = ? WHERE task_id = ?", (goal, r["task_id"]))
                counts["tasks"] += 1
            for r in conn.execute("SELECT item_id, value FROM task_items").fetchall():
                value = old.decrypt(r["value"])
                conn.execute(
                    "UPDATE task_items SET value = ?, value_hash = ? WHERE item_id = ?",
                    (new_cipher.encrypt(value), new_cipher.digest(value), r["item_id"]),
                )
                counts["task_items"] += 1
            for r in conn.execute("SELECT token, value FROM token_map").fetchall():
                value = old.decrypt(r["value"])
                conn.execute(
                    "UPDATE token_map SET value = ?, value_hash = ? WHERE token = ?",
                    (new_cipher.encrypt(value), new_cipher.digest(value), r["token"]),
                )
                counts["token_map"] += 1
            for r in conn.execute("SELECT alias_hash, alias FROM token_aliases").fetchall():
                alias = old.decrypt(r["alias"])
                conn.execute(
                    "UPDATE token_aliases SET alias_hash = ?, alias = ? WHERE alias_hash = ?",
                    (
                        new_cipher.digest(alias.casefold()),
                        new_cipher.encrypt(alias),
                        r["alias_hash"],
                    ),
                )
                counts["token_aliases"] += 1
            conn.execute(
                "INSERT OR REPLACE INTO handoff_meta (key, value) VALUES ('encryption', ?)",
                (new_cipher.name,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO handoff_meta (key, value) VALUES ('key_check', ?)",
                (new_cipher.encrypt(CHECK_PLAINTEXT),),
            )
        self.cipher = new_cipher
        self._key_check = self._read_key_check()
        self._scrub_cache = (-1, None, {})
        return counts

    def _dec(self, stored: str | None) -> str | None:
        return None if stored is None else self.cipher.decrypt(stored)

    # ------------------------------------------------------------------ writes
    def _mint(self, conn: Any, value: str, kind: str) -> str:
        """Return the token for `value`, minting `[KIND_n]` on first sight (inside a txn)."""
        digest = self.cipher.digest(value)
        row = conn.execute("SELECT token FROM token_map WHERE value_hash = ?", (digest,)).fetchone()
        if row:
            self._add_aliases(conn, value, kind, str(row["token"]))
            return str(row["token"])
        conn.execute(
            "INSERT INTO token_counters (kind, last_n) VALUES (?, 1)"
            " ON CONFLICT (kind) DO UPDATE SET last_n = last_n + 1",
            (kind,),
        )
        n = conn.execute("SELECT last_n FROM token_counters WHERE kind = ?", (kind,)).fetchone()[0]
        token = f"[{kind}_{n}]"
        conn.execute(
            "INSERT INTO token_map (token, kind, value_hash, value, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (token, kind, digest, self.cipher.encrypt(value), time.time()),
        )
        self._add_aliases(conn, value, kind, token)
        return token

    def _add_aliases(self, conn: Any, value: str, kind: str, token: str) -> None:
        """With scrub_variants, register shorter host forms as aliases of `token`."""
        if not self.scrub_variants or kind not in ("HOST", "URL"):
            return
        for alias in host_variants(value):
            conn.execute(
                "INSERT OR IGNORE INTO token_aliases (alias_hash, alias, token, created_at)"
                " VALUES (?, ?, ?, ?)",
                (
                    self.cipher.digest(alias.casefold()),
                    self.cipher.encrypt(alias),
                    token,
                    time.time(),
                ),
            )

    def upsert_task(
        self,
        *,
        task_id: str | None,
        goal: str | None,
        goal_tier: Tier | None,
        status: TaskStatus | None,
        actor: Mode,
    ) -> str:
        """Create a task (goal required) or update the given fields of an existing one."""
        if task_id is not None and not TASK_ID_RE.match(task_id):
            raise HandoffError(
                f"Invalid task_id {task_id!r}: use 1-64 chars of letters, digits, '.', '_', ':', '-'"
            )
        now = time.time()
        with self._write() as conn:
            row = (
                conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
                if task_id
                else None
            )
            if row is None:
                if not goal:
                    raise HandoffError("A new task needs a non-empty 'goal'")
                task_id = task_id or f"task-{uuid.uuid4().hex[:12]}"
                tier: Tier = goal_tier or "public"
                if tier == "public" and find_sensitive(self.scrub(goal) or ""):
                    tier = "local_only"  # secret scan: never store a secret-looking goal public
                token = self._mint(conn, goal, "GOAL") if tier == "local_only" else None
                conn.execute(
                    "INSERT INTO tasks (task_id, goal, goal_tier, goal_token, status,"
                    " created_at, updated_at, updated_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        task_id,
                        self.cipher.encrypt(goal),
                        tier,
                        token,
                        status or "open",
                        now,
                        now,
                        actor,
                    ),
                )
                return task_id

            new_goal = goal if goal else self.cipher.decrypt(str(row["goal"]))
            new_tier: Tier = goal_tier or row["goal_tier"]
            if row["goal_tier"] == "local_only" and goal_tier == "public" and not goal:
                raise HandoffError(
                    "Refusing to downgrade an existing local_only goal to public; "
                    "supply a new goal text to replace it"
                )
            if goal and new_tier == "public" and find_sensitive(self.scrub(goal) or ""):
                new_tier = "local_only"
            token = self._mint(conn, new_goal, "GOAL") if new_tier == "local_only" else None
            conn.execute(
                "UPDATE tasks SET goal = ?, goal_tier = ?, goal_token = ?, status = ?,"
                " updated_at = ?, updated_by = ? WHERE task_id = ?",
                (
                    self.cipher.encrypt(new_goal),
                    new_tier,
                    token,
                    status or row["status"],
                    now,
                    actor,
                    task_id,
                ),
            )
            return str(task_id)

    def add_item(
        self,
        *,
        task_id: str,
        section: Section,
        value: str,
        tier: Tier,
        kind: str | None,
        label: str | None,
        actor: Mode,
    ) -> dict[str, Any]:
        """Add an item to a section. Idempotent per (task, section, value); tiers only tighten.

        A `public` value that looks sensitive (see `find_sensitive`) is stored `local_only`;
        the result then carries `tier_auto_upgraded=True` and an `upgrade_reason`.
        """
        if section not in SECTIONS:
            raise HandoffError(f"Invalid section {section!r}: expected one of {list(SECTIONS)}")
        value = value.strip()
        if not value:
            raise HandoffError("'value' must be non-empty")
        now = time.time()
        digest = self.cipher.digest(value)
        with self._write() as conn:
            if not conn.execute("SELECT 1 FROM tasks WHERE task_id = ?", (task_id,)).fetchone():
                raise HandoffError(f"Unknown task_id {task_id!r}; call create_or_update_task first")
            existing = conn.execute(
                "SELECT * FROM task_items WHERE task_id = ? AND section = ? AND value_hash = ?",
                (task_id, section, digest),
            ).fetchone()
            effective: Tier = (
                "local_only"
                if tier == "local_only" or (existing and existing["tier"] == "local_only")
                else "public"
            )
            # Scan what the cloud would actually see: known values are already tokenized.
            sensitive = find_sensitive(self.scrub(value) or "") if effective == "public" else None
            if sensitive:
                effective = "local_only"
            token = None
            item_kind = None
            if effective == "local_only":
                fallback_kind = sensitive[0] if sensitive else None
                item_kind = sanitize_kind(
                    kind or (existing["kind"] if existing else None) or fallback_kind, value
                )
                token = self._mint(conn, value, item_kind)
            if existing:
                conn.execute(
                    "UPDATE task_items SET tier = ?, kind = ?, token = ?,"
                    " label = COALESCE(?, label) WHERE item_id = ?",
                    (effective, item_kind, token, label, existing["item_id"]),
                )
                item_id = int(existing["item_id"])
            else:
                item_id = int(
                    conn.execute(
                        "INSERT INTO task_items (task_id, section, value, value_hash, tier, kind,"
                        " label, token, source, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            task_id,
                            section,
                            self.cipher.encrypt(value),
                            digest,
                            effective,
                            item_kind,
                            label,
                            token,
                            actor,
                            now,
                        ),
                    ).lastrowid
                    or 0
                )
            conn.execute(
                "UPDATE tasks SET updated_at = ?, updated_by = ? WHERE task_id = ?",
                (now, actor, task_id),
            )
        return {
            "item_id": item_id,
            "created": existing is None,
            "tier": effective,
            "tier_kept_stricter": effective != tier and not sensitive,
            "tier_auto_upgraded": bool(sensitive),
            "upgrade_reason": f"looks like it contains: {sensitive[1]}" if sensitive else None,
            "token": token,
        }

    def remove_item(self, *, task_id: str, item_id: int, actor: Mode) -> dict[str, Any]:
        """Delete one item. Its token mapping is kept, so the value stays scrubbed everywhere."""
        with self._write() as conn:
            row = conn.execute(
                "SELECT * FROM task_items WHERE item_id = ? AND task_id = ?", (item_id, task_id)
            ).fetchone()
            if row is None:
                raise HandoffError(
                    f"No item {item_id} in task {task_id!r}; call get_handoff_state for item ids"
                )
            conn.execute("DELETE FROM task_items WHERE item_id = ?", (item_id,))
            conn.execute(
                "UPDATE tasks SET updated_at = ?, updated_by = ? WHERE task_id = ?",
                (time.time(), actor, task_id),
            )
        return {
            "item_id": item_id,
            "section": row["section"],
            "tier": row["tier"],
            "token": row["token"],
            "value": self.cipher.decrypt(row["value"]),
        }

    # ------------------------------------------------------------------ redaction
    def _scrubber(self) -> tuple[re.Pattern[str] | None, dict[str, str]]:
        """Compiled regex matching every known local-only value (rebuilt when tokens change)."""
        count_row = self.db.query_one(
            "SELECT (SELECT COUNT(*) FROM token_map) + (SELECT COUNT(*) FROM token_aliases) AS n"
        )
        count = int(count_row["n"]) if count_row else 0
        if count == self._scrub_cache[0]:
            return self._scrub_cache[1], self._scrub_cache[2]
        pairs = [
            (self.cipher.decrypt(r["value"]), str(r["token"]))
            for r in self.db.query("SELECT token, value FROM token_map")
        ]
        pairs += [
            (self.cipher.decrypt(r["alias"]), str(r["token"]))
            for r in self.db.query("SELECT token, alias FROM token_aliases")
        ]
        lookup: dict[str, str] = {}
        for value, token in sorted(pairs, key=lambda p: len(p[0]), reverse=True):
            lookup.setdefault(value.casefold(), token)
        parts = []
        for value in sorted(lookup, key=len, reverse=True):
            escaped = re.escape(value)
            if len(value) < SUBSTRING_SCRUB_MIN:
                escaped = rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])"
            parts.append(escaped)
        pattern = re.compile("|".join(parts), re.IGNORECASE) if parts else None
        self._scrub_cache = (count, pattern, lookup)
        return pattern, lookup

    def scrub(self, text: str | None) -> str | None:
        """Replace every known local-only value inside `text` with its token."""
        if not text:
            return text
        pattern, lookup = self._scrubber()
        if pattern is None:
            return text
        return pattern.sub(lambda m: lookup.get(m.group(0).casefold(), "[REDACTED]"), text)

    def rehydrate(self, text: str | None, token_values: dict[str, str]) -> str | None:
        """Replace tokens inside `text` with their real values (local mode only)."""
        if not text:
            return text
        return TOKEN_RE.sub(lambda m: token_values.get(m.group(0), m.group(0)), text)

    def _token_values(self) -> dict[str, str]:
        return {
            str(r["token"]): self.cipher.decrypt(r["value"])
            for r in self.db.query("SELECT token, value FROM token_map")
        }

    # ------------------------------------------------------------------ reads
    def resolve(self, token: str) -> dict[str, Any] | None:
        """Look up the real value behind a token."""
        row = self.db.query_one("SELECT * FROM token_map WHERE token = ?", (token.strip(),))
        if row is None:
            return None
        return {
            "token": row["token"],
            "kind": row["kind"],
            "value": self.cipher.decrypt(row["value"]),
            "created_at": _iso(row["created_at"]),
        }

    def render(self, task_id: str, mode: Mode) -> dict[str, Any]:
        """Return the full envelope for `task_id`, redacted for cloud or hydrated for local."""
        task = self.db.query_one("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
        if task is None:
            raise HandoffError(f"Unknown task_id {task_id!r}; call list_tasks to see ids")
        items = self.db.query(
            "SELECT * FROM task_items WHERE task_id = ? ORDER BY item_id", (task_id,)
        )
        tokens = self._token_values() if mode == "local" else {}

        def text(value: str | None) -> str | None:
            return self.scrub(value) if mode == "cloud" else self.rehydrate(value, tokens)

        if mode == "cloud" and task["goal_tier"] == "local_only":
            goal = task["goal_token"]
        else:
            goal = text(self._dec(task["goal"]))

        envelope: dict[str, Any] = {
            "task_id": task["task_id"],
            "mode": mode,
            "goal": goal,
            "goal_tier": task["goal_tier"],
            "status": task["status"],
            "created_at": _iso(task["created_at"]),
            "updated_at": _iso(task["updated_at"]),
            "updated_by": task["updated_by"],
        }
        tokens_seen: set[str] = set()
        for section in SECTIONS:
            envelope[section] = []
        for item in items:
            entry: dict[str, Any] = {"id": item["item_id"], "tier": item["tier"]}
            if item["tier"] == "local_only":
                if mode == "cloud":
                    entry["value"] = item["token"]
                    tokens_seen.add(item["token"])
                else:
                    entry["value"] = self._dec(item["value"])
                    entry["token"] = item["token"]
                entry["kind"] = item["kind"]
            else:
                entry["value"] = text(self._dec(item["value"]))
            if item["label"]:
                entry["label"] = text(item["label"])
            entry["source"] = item["source"]
            envelope[item["section"]].append(entry)

        if mode == "cloud":
            body = repr(envelope)
            tokens_seen.update(m.group(0) for m in TOKEN_RE.finditer(body))
            envelope["redaction"] = {
                "tokens_in_view": sorted(tokens_seen),
                "note": "Bracketed tokens like [HOST_1] stand for local-only values. "
                "Use them verbatim; the local side resolves them.",
            }
        return envelope

    def list_tasks(self, mode: Mode, status: TaskStatus | None, limit: int) -> list[dict[str, Any]]:
        """Summaries of tasks, most recently updated first."""
        sql = "SELECT * FROM tasks"
        params: list[Any] = []
        if status:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY updated_at DESC LIMIT ?"
        params.append(max(1, min(limit, 500)))
        tasks = self.db.query(sql, params)
        counts: dict[str, dict[str, int]] = {}
        for r in self.db.query(
            "SELECT task_id, section, COUNT(*) AS n FROM task_items GROUP BY task_id, section"
        ):
            counts.setdefault(r["task_id"], {})[r["section"]] = r["n"]
        tokens = self._token_values() if mode == "local" else {}
        out = []
        for t in tasks:
            if mode == "cloud":
                goal = (
                    t["goal_token"]
                    if t["goal_tier"] == "local_only"
                    else self.scrub(self._dec(t["goal"]))
                )
            else:
                goal = self.rehydrate(self._dec(t["goal"]), tokens)
            out.append(
                {
                    "task_id": t["task_id"],
                    "goal": goal,
                    "status": t["status"],
                    "updated_at": _iso(t["updated_at"]),
                    "item_counts": {s: counts.get(t["task_id"], {}).get(s, 0) for s in SECTIONS},
                }
            )
        return out
