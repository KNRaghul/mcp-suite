"""v0.3 protocol features: 2026-07-28 cache hints, Mcp-Method/Mcp-Name enforcement, trace logs."""

from __future__ import annotations

import logging
import os
import subprocess
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters, stdio_client
from mcp.client.stdio import get_default_environment
from mcp_types import RequestParamsMeta

from mcp_suite.shared.log import _TraceFilter, current_trace, trace_fields
from tests.conftest import DUMMY_UPSTREAM, PY, ROOT
from tests.test_transports import _free_port, _wait_for_port

TRACEPARENT = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
TRACE_META = cast(
    RequestParamsMeta,
    {"traceparent": TRACEPARENT, "tracestate": "vendor=abc", "baggage": "user=42"},
)


@asynccontextmanager
async def modern_session(
    args: list[str], errlog: Path | None = None
) -> AsyncIterator[ClientSession]:
    """A stdio session negotiated with `server/discover` (protocol 2026-07-28)."""
    params = StdioServerParameters(
        command=PY, args=args, cwd=str(ROOT), env={**get_default_environment(), **os.environ}
    )
    with open(errlog or os.devnull, "w") as err:  # noqa: ASYNC230 - test setup, before any I/O
        async with (
            stdio_client(params, errlog=err) as (read, write),
            ClientSession(read, write) as s,
        ):
            await s.discover()
            assert s.protocol_version == "2026-07-28"
            yield s


def _servers(tmp: Path) -> dict[str, list[str]]:
    return {
        "privacy_handoff": [
            "-m",
            "mcp_suite.servers.privacy_handoff",
            "--mode",
            "local",
            "--db",
            str(tmp / "p.db"),
        ],
        "local_batch": ["-m", "mcp_suite.servers.local_batch", "--output-dir", str(tmp / "b")],
        "auto_healer": [
            "-m",
            "mcp_suite.servers.auto_healer",
            "--db",
            str(tmp / "h.db"),
            "--",
            PY,
            DUMMY_UPSTREAM,
        ],
    }


@pytest.mark.parametrize("name", ["privacy_handoff", "local_batch"])
async def test_static_servers_send_private_five_minute_cache_hints(
    name: str, tmp_path: Path
) -> None:
    async with modern_session(_servers(tmp_path)[name]) as session:
        tools = await session.list_tools()
        assert (tools.ttl_ms, tools.cache_scope) == (300_000, "private")


async def test_auto_healer_tool_list_is_not_cached(tmp_path: Path) -> None:
    async with modern_session(_servers(tmp_path)["auto_healer"]) as session:
        tools = await session.list_tools()
        assert not tools.ttl_ms  # upstream tools can change at any time


async def test_trace_id_appears_in_stderr_logs(tmp_path: Path) -> None:
    errlog = tmp_path / "err.log"
    async with modern_session(_servers(tmp_path)["privacy_handoff"], errlog) as session:
        res = await session.call_tool("list_tasks", {}, meta=TRACE_META)
        assert not res.is_error
        untraced = await session.call_tool("list_tasks", {})
        assert not untraced.is_error
    lines = [ln for ln in errlog.read_text().splitlines() if "mcp_suite.trace" in ln]
    assert lines == [lines[0]]  # exactly one correlation line: the traced call only
    assert lines[0].endswith(
        "tools/call list_tasks trace_id=0af7651916cd43dd8448eb211c80319c span_id=b7ad6b7169203331"
    )


def test_trace_helpers() -> None:
    assert trace_fields({"traceparent": TRACEPARENT, "baggage": "", "x": "y", "tracestate": 3}) == {
        "traceparent": TRACEPARENT
    }
    assert trace_fields(None) == {}
    assert current_trace() == {}  # outside any request
    record = logging.LogRecord("n", logging.INFO, "f", 1, "m", None, None)
    _TraceFilter().filter(record)
    assert record.__dict__["trace"] == ""  # untraced lines are unchanged


def test_http_rejects_mismatched_mcp_method_and_name_headers(tmp_path: Path) -> None:
    port = _free_port()
    cmd = [
        PY,
        "-m",
        "mcp_suite.servers.local_batch",
        "--transport",
        "streamable-http",
        "--port",
        str(port),
        "--output-dir",
        str(tmp_path / "b"),
    ]
    proc = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        _wait_for_port(port, proc)
        body: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "get_local_capacity",
                "arguments": {"max_parallel": 1},
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientCapabilities": {},
                },
            },
        }

        def post(method: str, name: str) -> httpx.Response:
            headers = {
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2026-07-28",
                "Mcp-Method": method,
                "Mcp-Name": name,
            }
            return httpx.post(
                f"http://127.0.0.1:{port}/mcp", json=body, headers=headers, timeout=30
            )

        wrong_method = post("tools/list", "get_local_capacity")
        assert wrong_method.status_code == 400
        assert wrong_method.json()["error"]["code"] == -32020  # HEADER_MISMATCH
        wrong_name = post("tools/call", "run_verified_batch")
        assert wrong_name.status_code == 400
        assert "mcp-name" in wrong_name.json()["error"]["message"]
        ok = post("tools/call", "get_local_capacity")
        assert ok.status_code == 200 and "safe_concurrency" in ok.text
        assert proc.stdout is not None
    finally:
        proc.terminate()
        out, _ = proc.communicate(timeout=10)
    assert out == b""  # HTTP mode never writes to stdout
