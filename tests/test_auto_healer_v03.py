"""auto_healer v0.3: restart circuit breaker and W3C trace-context forwarding (real stdio)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import anyio
from mcp_types import RequestParamsMeta

from tests.conftest import text_of
from tests.test_auto_healer_resilience import proxy_session

TRACEPARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"


async def test_crash_loop_opens_the_breaker_and_fails_fast(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    async with proxy_session(db, "--max-restarts", "2", "--restart-window", "30") as session:
        for _ in range(2):  # two crashes -> two restarts, both allowed
            res = await session.call_tool("crash_server", {})
            assert "was restarted" in text_of(res)
        third = await session.call_tool("crash_server", {})
        assert third.is_error
        assert "circuit breaker open" in text_of(third)
        assert "restarted 2 times within 30s" in text_of(third)

        # While open: no new process is spawned; the call fails fast with the diagnostic.
        with anyio.fail_after(5):
            blocked = await session.call_tool("search", {"query": "x"})
        assert blocked.is_error
        assert text_of(blocked).startswith("Upstream server is down and could not be restarted")
        assert "circuit breaker open" in text_of(blocked)


async def test_breaker_closes_again_after_the_window(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    async with proxy_session(db, "--max-restarts", "1", "--restart-window", "1") as session:
        await session.call_tool("crash_server", {})  # restart #1 (allowed)
        tripped = await session.call_tool("crash_server", {})
        assert "circuit breaker open" in text_of(tripped)
        await anyio.sleep(1.3)
        recovered = await session.call_tool("search", {"query": "back"})
        assert not recovered.is_error, text_of(recovered)
        assert (recovered.meta or {})["auto_healer"]["upstream_restarted"] is True


async def test_zero_max_restarts_disables_the_breaker(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    async with proxy_session(db, "--max-restarts", "0") as session:
        for _ in range(4):
            res = await session.call_tool("crash_server", {})
            assert "was restarted" in text_of(res)


async def test_only_w3c_trace_keys_are_forwarded_upstream(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    meta = cast(
        RequestParamsMeta,
        {
            "traceparent": TRACEPARENT,
            "tracestate": "congo=t61rcWkgMzE",
            "baggage": "tenant=acme",
            "model_id": "qwen3:4b",  # proxy-local: used for telemetry, never forwarded
        },
    )
    async with proxy_session(db) as session:
        res = await session.call_tool("echo_meta", {}, meta=meta)
        assert not res.is_error, text_of(res)
        seen = json.loads(text_of(res))
        assert seen["traceparent"] == TRACEPARENT
        assert seen["tracestate"] == "congo=t61rcWkgMzE"
        assert seen["baggage"] == "tenant=acme"
        assert "model_id" not in seen

        untraced = json.loads(text_of(await session.call_tool("echo_meta", {})))
        assert not {"traceparent", "tracestate", "baggage"} & set(untraced)


async def test_healed_call_keeps_trace_and_reports_repairs(tmp_path: Path) -> None:
    db = tmp_path / "h.db"
    meta = cast(RequestParamsMeta, {"traceparent": TRACEPARENT})
    async with proxy_session(db) as session:
        res = await session.call_tool("search", {"qeury": "traced", "limit": "1"}, meta=meta)
        assert not res.is_error
        repairs = (res.meta or {})["auto_healer"]["repairs"]
        assert {r["kind"] for r in repairs} == {"key_rename", "type_coerce"}
