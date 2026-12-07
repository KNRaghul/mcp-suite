"""Dual transport: every server over streamable-http, plus the live stdio purity verification."""

from __future__ import annotations

import os
import socket
import subprocess
import time
from pathlib import Path
from typing import IO

import anyio
import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from scripts.verify_stdio import audit_stdout, run_all
from tests.conftest import DUMMY_UPSTREAM, OLLAMA_MODEL, PY, ROOT, text_of


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_for_port(port: int, proc: subprocess.Popen[bytes], timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"server exited early with code {proc.returncode}")
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.1)
    raise TimeoutError(f"port {port} never opened")


def _server_cmd(name: str, tmp: Path) -> tuple[list[str], str, dict[str, object]]:
    if name == "auto_healer":
        return (
            [
                "-m",
                "mcp_suite.servers.auto_healer",
                "--db",
                str(tmp / "h.db"),
                "--",
                PY,
                DUMMY_UPSTREAM,
            ],
            "search",
            {"qeury": "http", "limit": "2"},
        )
    if name == "privacy_handoff":
        return (
            [
                "-m",
                "mcp_suite.servers.privacy_handoff",
                "--mode",
                "cloud",
                "--db",
                str(tmp / "p.db"),
            ],
            "create_or_update_task",
            {"goal": "over http"},
        )
    return (
        ["-m", "mcp_suite.servers.local_batch", "--output-dir", str(tmp / "b")],
        "get_local_capacity",
        {"max_parallel": 1},
    )


def _start_http_server(args: list[str], port: int, stderr: IO[bytes]) -> subprocess.Popen[bytes]:
    cmd = [PY, *args[:2], "--transport", "streamable-http", "--port", str(port), *args[2:]]
    return subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=stderr)


@pytest.mark.parametrize("name", ["auto_healer", "privacy_handoff", "local_batch"])
async def test_streamable_http_transport(name: str, tmp_path: Path) -> None:
    args, tool, tool_args = _server_cmd(name, tmp_path)
    port = _free_port()
    stderr_log = (tmp_path / "stderr.log").open("wb")
    proc = _start_http_server(args, port, stderr_log)
    try:
        _wait_for_port(port, proc)
        async with (
            streamable_http_client(f"http://127.0.0.1:{port}/mcp") as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            tools = [t.name for t in (await session.list_tools()).tools]
            assert tool in tools
            result = await session.call_tool(tool, tool_args)
            assert not result.is_error, text_of(result)
    finally:
        proc.terminate()
        stdout, _ = proc.communicate(timeout=20)
        stderr_log.close()
    assert stdout == b"", f"{name} wrote to stdout in HTTP mode: {stdout[:200]!r}"
    assert b"streamable-http" in (tmp_path / "stderr.log").read_bytes()  # logs went to stderr


def test_audit_detects_pollution() -> None:
    clean = b'{"jsonrpc":"2.0","id":1,"result":{}}\n'
    assert audit_stdout(clean).clean
    dirty = audit_stdout(clean + b"DEBUG: loaded config\n")
    assert not dirty.clean and dirty.invalid == ["DEBUG: loaded config"]
    assert not audit_stdout(b"").clean  # no frames at all is not a pass


def test_live_stdio_handshake_and_stdout_purity_all_servers() -> None:
    """Real stdio subprocesses via stdio_client: initialize -> list_tools -> call_tool."""
    skip_live = os.environ.get("SKIP_LIVE_OLLAMA") == "1"  # CI: no local model
    results = anyio.run(run_all, skip_live, OLLAMA_MODEL)
    by_name = {r.name.split(" ")[0]: r for r in results}
    for name in ("auto_healer", "privacy_handoff", "local_batch"):
        r = by_name[name]
        assert r.handshake, r.error
        assert r.audit.clean, f"{name} stray stdout: {r.audit.invalid}"
        assert r.audit.valid_frames >= 3  # initialize + tools/list + >=1 tools/call
        assert all(c["ok"] for c in r.calls.values()), r.calls
    assert by_name["dummy_upstream"].audit.clean  # print() inside a tool stayed off the wire
    negative = by_name["negative"]
    assert negative.audit.invalid == ["stray-non-jsonrpc-line"]  # the audit really detects it


async def test_http_bearer_auth_rejects_missing_token_and_accepts_valid(tmp_path: Path) -> None:
    from mcp.shared._httpx_utils import create_mcp_http_client

    port = _free_port()
    args = [
        "-m",
        "mcp_suite.servers.privacy_handoff",
        "--mode",
        "cloud",
        "--db",
        str(tmp_path / "p.db"),
    ]
    stderr_log = (tmp_path / "stderr.log").open("wb")
    proc = _start_http_server([*args, "--auth-token", "s3cret-token"], port, stderr_log)
    url = f"http://127.0.0.1:{port}/mcp"
    try:
        _wait_for_port(port, proc)
        async with httpx.AsyncClient() as plain:
            init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
            assert (await plain.post(url, json=init)).status_code == 401
            wrong = {"Authorization": "Bearer nope"}
            assert (await plain.post(url, json=init, headers=wrong)).status_code == 401
        client = create_mcp_http_client(headers={"Authorization": "Bearer s3cret-token"})
        async with (
            client,
            streamable_http_client(url, http_client=client) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            result = await session.call_tool("list_tasks", {})
            assert not result.is_error, text_of(result)
    finally:
        proc.terminate()
        proc.communicate(timeout=20)
        stderr_log.close()
    assert b"auth: bearer" in (tmp_path / "stderr.log").read_bytes()


def test_local_mode_refuses_public_bind_without_token(tmp_path: Path) -> None:
    cmd = [
        PY,
        "-m",
        "mcp_suite.servers.privacy_handoff",
        "--mode",
        "local",
        "--db",
        str(tmp_path / "p.db"),
    ]
    cmd += ["--transport", "streamable-http", "--host", "0.0.0.0", "--port", str(_free_port())]
    done = subprocess.run(cmd, cwd=ROOT, capture_output=True, timeout=30, env=_no_token_env())
    assert done.returncode == 2
    assert b"refusing to bind non-loopback host" in done.stderr
    assert done.stdout == b""


def _no_token_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k != "MCP_AUTH_TOKEN"}
