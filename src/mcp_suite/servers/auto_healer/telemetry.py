"""SQLite telemetry for the auto-healer: one row per proxied tool call."""

from __future__ import annotations

import json
import time
from collections import Counter
from pathlib import Path
from typing import Any, Literal

from mcp_suite.shared.db import SQLiteStore

CallStatus = Literal["clean_pass", "healed_pass", "failed"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS healer_calls (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ts              REAL    NOT NULL,
    tool            TEXT    NOT NULL,
    status          TEXT    NOT NULL CHECK (status IN ('clean_pass', 'healed_pass', 'failed')),
    stage           TEXT,
    repairs         TEXT    NOT NULL DEFAULT '[]',
    model_id        TEXT,
    client          TEXT,
    latency_ms      REAL,
    error_hint      TEXT,
    raw_error_chars INTEGER,
    hint_chars      INTEGER
);
CREATE INDEX IF NOT EXISTS idx_healer_calls_ts ON healer_calls (ts);
CREATE INDEX IF NOT EXISTS idx_healer_calls_tool ON healer_calls (tool);
"""


class TelemetryStore:
    """Append-only call log plus aggregate queries."""

    def __init__(self, path: str | Path) -> None:
        self.store = SQLiteStore(path, _SCHEMA)

    def record(
        self,
        *,
        tool: str,
        status: CallStatus,
        repairs: list[dict[str, str]],
        model_id: str | None,
        client: str | None,
        latency_ms: float,
        stage: str | None = None,
        error_hint: str | None = None,
        raw_error_chars: int | None = None,
    ) -> int:
        """Persist one call outcome and return its row id."""
        return self.store.execute(
            "INSERT INTO healer_calls (ts, tool, status, stage, repairs, model_id, client,"
            " latency_ms, error_hint, raw_error_chars, hint_chars)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                time.time(),
                tool,
                status,
                stage,
                json.dumps(repairs),
                model_id,
                client,
                round(latency_ms, 2),
                error_hint,
                raw_error_chars,
                len(error_hint) if error_hint else None,
            ),
        )

    def prune(self, older_than_days: float) -> int:
        """Delete rows older than `older_than_days`; returns how many were removed."""
        cutoff = time.time() - older_than_days * 86400
        with self.store.transaction() as conn:
            return conn.execute("DELETE FROM healer_calls WHERE ts < ?", (cutoff,)).rowcount

    def summary(
        self, limit: int = 20, tool: str | None = None, since_hours: float | None = None
    ) -> dict[str, Any]:
        """Aggregate counts, heal/failure rates, top repair kinds and the most recent calls."""
        where: list[str] = ["1=1"]
        params: list[Any] = []
        if tool:
            where.append("tool = ?")
            params.append(tool)
        if since_hours is not None:
            where.append("ts >= ?")
            params.append(time.time() - since_hours * 3600)
        clause = " AND ".join(where)

        counts = {s: 0 for s in ("clean_pass", "healed_pass", "failed")}
        for row in self.store.query(
            f"SELECT status, COUNT(*) AS n FROM healer_calls WHERE {clause} GROUP BY status",
            params,
        ):
            counts[row["status"]] = row["n"]
        total = sum(counts.values())

        repair_kinds: Counter[str] = Counter()
        for row in self.store.query(
            f"SELECT repairs FROM healer_calls WHERE {clause} AND status = 'healed_pass'", params
        ):
            repair_kinds.update(r["kind"] for r in json.loads(row["repairs"]))

        by_model = [
            {
                "model_id": r["model_id"],
                "calls": r["n"],
                "failed": r["failed"],
                "healed": r["healed"],
            }
            for r in self.store.query(
                "SELECT model_id, COUNT(*) AS n,"
                " SUM(status = 'failed') AS failed, SUM(status = 'healed_pass') AS healed"
                f" FROM healer_calls WHERE {clause} GROUP BY model_id ORDER BY n DESC",
                params,
            )
        ]
        saved = self.store.query_one(
            "SELECT COALESCE(SUM(raw_error_chars - hint_chars), 0) AS saved FROM healer_calls"
            f" WHERE {clause} AND raw_error_chars IS NOT NULL AND hint_chars IS NOT NULL",
            params,
        )
        recent = [
            {
                "id": r["id"],
                "ts": r["ts"],
                "tool": r["tool"],
                "status": r["status"],
                "stage": r["stage"],
                "repairs": json.loads(r["repairs"]),
                "model_id": r["model_id"],
                "latency_ms": r["latency_ms"],
                "error_hint": r["error_hint"],
            }
            for r in self.store.query(
                f"SELECT * FROM healer_calls WHERE {clause} ORDER BY id DESC LIMIT ?",
                [*params, max(0, min(limit, 500))],
            )
        ]
        return {
            "total_calls": total,
            "counts": counts,
            "heal_rate": round(counts["healed_pass"] / total, 4) if total else 0.0,
            "failure_rate": round(counts["failed"] / total, 4) if total else 0.0,
            "top_repairs": [{"kind": k, "count": n} for k, n in repair_kinds.most_common(10)],
            "by_model": by_model,
            "error_chars_saved": int(saved["saved"]) if saved else 0,
            "recent": recent,
        }
