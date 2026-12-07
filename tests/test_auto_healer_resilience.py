"""auto_healer resilience: upstream restart, list_changed, resource/prompt pass-through,
--no-local-validation and telemetry retention. All against a real stdio upstream."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import mcp_types as types
from mcp import ClientSession, StdioServerParameters, stdio_client
from mcp.client.session import IncomingMessage

from mcp_suite.servers.auto_healer.telemetry import TelemetryStore
from tests.conftest import DUMMY_UPSTREAM, PY, ROOT, text_of


@asynccontextmanager
async def proxy_session(
    db: Path, *extra: str, tools_changed: anyio.Event | None = None
) -> AsyncIterator[ClientSession]:
    async def on_message(message: IncomingMessage) -> None:
        if tools_changed is not None and isinstance(message, types.ToolListChangedNotification):
            tools_changed.set()

    args = [
        "-m",
        "mcp_suite.servers.auto_healer",
        "--db",
        str(db),
        *extra,
        "--",
        PY,
        DUMMY_UPSTREAM,
    ]
    params = StdioServerParameters(command=PY, args=args, cwd=str(ROOT))
    async with (
        stdio_client(params) as (read, write),
        ClientSession(read, write, message_handler=on_message) as session,
    ):
        await session.initialize()
        yield session


def stages(db: Path) -> list[tuple[str, str, str | None]]:
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT tool, status, stage FROM healer_calls ORDER BY id").fetchall()
    finally:
        conn.close()


async def test_upstream_crash_mid_call_is_restarted_not_replayed(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    async with proxy_session(db) as session:
        crashed = await session.call_tool("crash_server", {"exit_code": "7"})
        assert crashed.is_error
        hint = text_of(crashed)
        assert "crashed while running 'crash_server'" in hint and "restarted" in hint
        assert "\n" not in hint
        # The restarted upstream serves the next call normally.
        ok = await session.call_tool("search", {"query": "after restart"})
        assert not ok.is_error, text_of(ok)
        assert json.loads(text_of(ok))["received"]["query"] == "after restart"
    assert stages(db)[0] == ("crash_server", "failed", "upstream")
    assert stages(db)[1][:2] == ("search", "clean_pass")


async def test_upstream_dead_while_idle_is_restarted_before_forwarding(tmp_path: Path) -> None:
    async with proxy_session(tmp_path / "h.db") as session:
        reply = await session.call_tool("crash_server", {"delay_s": 0.2})
        assert not reply.is_error
        await anyio.sleep(1.0)  # upstream exits while nothing is in flight
        result = await session.call_tool("read_file", {"path": "/etc/hosts"})
        assert not result.is_error, text_of(result)  # forwarded after a transparent restart
        assert result.meta["auto_healer"]["upstream_restarted"] is True  # type: ignore[index]


async def test_tools_list_changed_is_followed_and_forwarded(tmp_path: Path) -> None:
    changed = anyio.Event()
    async with proxy_session(tmp_path / "h.db", tools_changed=changed) as session:
        await session.list_tools()  # registers this client for list_changed forwarding
        added = await session.call_tool("add_dynamic_tool", {"name": "echo_extra"})
        assert not added.is_error, text_of(added)
        result = await session.call_tool("echo_extra", {"text": "hi"})  # new tool is routable
        assert not result.is_error, text_of(result)
        assert text_of(result) == "echo_extra: hi"
        names = {t.name for t in (await session.list_tools()).tools}
        assert "echo_extra" in names
        with anyio.fail_after(5):
            await changed.wait()  # the upstream notification was forwarded to this client


async def test_resources_and_prompts_pass_through(tmp_path: Path) -> None:
    async with proxy_session(tmp_path / "h.db") as session:
        resources = (await session.list_resources()).resources
        assert [str(r.uri) for r in resources] == ["dummy://readme"]
        read = await session.read_resource("dummy://readme")
        contents = read.contents[0]
        assert isinstance(contents, types.TextResourceContents)
        assert contents.text == "dummy upstream readme"
        prompts = (await session.list_prompts()).prompts
        assert [p.name for p in prompts] == ["triage"]
        prompt = await session.get_prompt("triage", {"ticket_id": "42"})
        message = prompt.messages[0].content
        assert isinstance(message, types.TextContent) and "ticket 42" in message.text


async def test_no_local_validation_lets_upstream_judge(tmp_path: Path) -> None:
    db_on, db_off = tmp_path / "on.db", tmp_path / "off.db"
    async with proxy_session(db_on) as session:
        assert (await session.call_tool("search", {"limit": 3})).is_error
    async with proxy_session(db_off, "--no-local-validation") as session:
        assert (await session.call_tool("search", {"limit": 3})).is_error
    assert stages(db_on)[0][2] == "validation"  # rejected locally
    assert stages(db_off)[0][2] == "upstream"  # forwarded; the upstream rejected it


def test_telemetry_retention_prunes_only_old_rows(tmp_path: Path) -> None:
    store = TelemetryStore(tmp_path / "t.db")
    for _ in range(3):
        store.record(
            tool="x", status="clean_pass", repairs=[], model_id=None, client=None, latency_ms=1
        )
    old = time.time() - 10 * 86400
    store.store.execute("UPDATE healer_calls SET ts = ? WHERE id <= 2", (old,))
    assert store.prune(7) == 2
    assert store.summary()["total_calls"] == 1
    assert store.prune(7) == 0
    store.store.close()


async def test_telemetry_days_flag_prunes_at_startup(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    store = TelemetryStore(db)
    store.record(tool="x", status="failed", repairs=[], model_id=None, client=None, latency_ms=1)
    store.store.execute("UPDATE healer_calls SET ts = ?", (time.time() - 30 * 86400,))
    store.store.close()
    async with proxy_session(db, "--telemetry-days", "7") as session:
        summary = (await session.call_tool("get_healer_telemetry", {})).structured_content
        assert summary is not None and summary["total_calls"] == 0
