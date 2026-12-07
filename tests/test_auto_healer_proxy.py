"""Integration: auto-healer proxy in front of a real dummy upstream, both as stdio subprocesses."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import cast

import pytest
from mcp_types import RequestParamsMeta

from tests.conftest import DUMMY_UPSTREAM, PY, stdio_session, text_of


@pytest.fixture
def proxy(tmp_path: Path) -> tuple[list[str], Path]:
    """Proxy command line + telemetry DB path. Each test opens its own session (in-task)."""
    db = tmp_path / "healer.db"
    args = [
        "-m",
        "mcp_suite.servers.auto_healer",
        "--db",
        str(db),
        "--model-id",
        "test-model",
        "--",
        PY,
        DUMMY_UPSTREAM,
    ]
    return args, db


def rows(db: Path) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM healer_calls ORDER BY id").fetchall()
    finally:
        conn.close()


async def test_discovers_and_reexposes_upstream_tools(proxy: tuple[list[str], Path]) -> None:
    args, _db = proxy
    async with stdio_session(args) as session:
        tools = {t.name: t for t in (await session.list_tools()).tools}
        assert {
            "search",
            "read_file",
            "set_status",
            "set_priority",
            "connect_db",
            "noisy_echo",
        } <= set(tools)
        assert "get_healer_telemetry" in tools
        assert tools["set_status"].input_schema["properties"]["status"]["enum"] == [
            "open",
            "closed",
            "in_progress",
        ]


async def test_fuzzy_key_repair(proxy: tuple[list[str], Path]) -> None:
    args, _db = proxy
    async with stdio_session(args) as session:
        result = await session.call_tool(
            "read_file", {"filepath": "/var/log/app.log", "maxLines": "10"}
        )
        assert not result.is_error
        assert json.loads(text_of(result)) == {"path": "/var/log/app.log", "max_lines": 10}
        repairs = result.meta["auto_healer"]["repairs"]  # type: ignore[index]
        assert {"kind": "key_rename", "path": "filepath", "detail": "filepath -> path"} in repairs


async def test_type_coercion_reaches_upstream_with_real_types(
    proxy: tuple[list[str], Path],
) -> None:
    args, _db = proxy
    async with stdio_session(args) as session:
        result = await session.call_tool(
            "search",
            {
                "query": "login",
                "limit": "50",
                "include_archived": "true",
                "min_score": "3.14",
                "tags": "urgent",
            },
        )
        body = json.loads(text_of(result))
        assert body["received"] == {
            "query": "login",
            "limit": 50,
            "include_archived": True,
            "min_score": 3.14,
            "tags": ["urgent"],
        }
        assert body["types"] == {
            "include_archived": "bool",
            "limit": "int",
            "min_score": "float",
            "query": "str",
            "tags": "list",
        }


async def test_enum_case_normalization(proxy: tuple[list[str], Path]) -> None:
    args, _db = proxy
    async with stdio_session(args) as session:
        r1 = await session.call_tool("set_status", {"ticket_id": "7", "status": "CLOSED"})
        r2 = await session.call_tool("set_status", {"ticket_id": 7, "status": "In Progress"})
        assert json.loads(text_of(r1)) == {"ticket_id": 7, "status": "closed"}
        assert json.loads(text_of(r2)) == {"ticket_id": 7, "status": "in_progress"}


async def test_unfixable_args_fail_locally_with_one_line_hint(
    proxy: tuple[list[str], Path],
) -> None:
    args, db = proxy
    async with stdio_session(args) as session:
        result = await session.call_tool("set_status", {"ticket_id": 1, "status": "active"})
        assert result.is_error
        assert (
            text_of(result)
            == "Invalid arg 'status': expected one of ['open', 'closed', 'in_progress'], got 'active'"
        )
        last = rows(db)[-1]
        assert (last["status"], last["stage"]) == ("failed", "validation")


async def test_verbose_upstream_pydantic_error_is_compressed(proxy: tuple[list[str], Path]) -> None:
    args, db = proxy
    async with stdio_session(args) as session:
        result = await session.call_tool("set_priority", {"ticket_id": 3, "priority": "urgent"})
        assert result.is_error
        assert (
            text_of(result)
            == "Invalid arg 'priority': expected one of ['low', 'medium', 'high'], got 'urgent'"
        )
        last = rows(db)[-1]
        assert last["stage"] == "upstream"
        assert last["raw_error_chars"] > 3 * last["hint_chars"]


async def test_upstream_traceback_is_compressed(proxy: tuple[list[str], Path]) -> None:
    args, db = proxy
    async with stdio_session(args) as session:
        result = await session.call_tool("connect_db", {"name": "prod"})
        hint = text_of(result)
        assert result.is_error
        assert hint == "ConnectionError: could not connect to database 'prod': missing config"
        assert rows(db)[-1]["raw_error_chars"] > 500  # the real traceback was long


async def test_misspelled_tool_name_is_routed(proxy: tuple[list[str], Path]) -> None:
    args, _db = proxy
    async with stdio_session(args) as session:
        result = await session.call_tool("serch", {"query": "q"})
        assert not result.is_error
        assert result.meta["auto_healer"]["repairs"][0]["kind"] == "tool_rename"  # type: ignore[index]
        unknown = await session.call_tool("launch_rockets", {})
        assert unknown.is_error and text_of(unknown).startswith("Unknown tool 'launch_rockets'")


async def test_telemetry_records_every_call_in_sqlite(proxy: tuple[list[str], Path]) -> None:
    args, db = proxy
    async with stdio_session(args) as session:
        await session.call_tool("search", {"query": "exact", "limit": 1})  # clean
        await session.call_tool("search", {"qeury": "typo"})  # healed
        await session.call_tool("set_status", {"ticket_id": 1, "status": "nope"})  # failed
        await session.call_tool(
            "search", {"query": "m"}, meta=cast(RequestParamsMeta, {"model_id": "qwen3:4b"})
        )  # per-call model

        recorded = rows(db)
        assert [r["status"] for r in recorded] == [
            "clean_pass",
            "healed_pass",
            "failed",
            "clean_pass",
        ]
        assert [r["model_id"] for r in recorded] == [
            "test-model",
            "test-model",
            "test-model",
            "qwen3:4b",
        ]
        assert json.loads(recorded[0]["repairs"]) == []
        assert json.loads(recorded[1]["repairs"])[0]["kind"] == "key_rename"
        assert all(r["latency_ms"] >= 0 for r in recorded)

        telemetry = await session.call_tool("get_healer_telemetry", {"limit": "10"})
        summary = telemetry.structured_content
        assert summary is not None
        assert summary["counts"] == {"clean_pass": 2, "healed_pass": 1, "failed": 1}
        assert summary["total_calls"] == 4
        assert summary["heal_rate"] == 0.25
        assert summary["top_repairs"] == [{"kind": "key_rename", "count": 1}]
        assert len(rows(db)) == 4  # the telemetry call itself is not recorded


async def test_stray_print_in_upstream_does_not_break_proxy(proxy: tuple[list[str], Path]) -> None:
    args, _db = proxy
    async with stdio_session(args) as session:
        result = await session.call_tool("noisy_echo", {"text": "still clean"})
        assert text_of(result) == "still clean"
