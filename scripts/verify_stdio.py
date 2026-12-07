"""Live end-to-end MCP protocol verification over real stdio subprocesses.

For each server this script:
  1. spawns it through `scripts/stdout_tap.py` using `mcp.client.stdio.stdio_client`,
  2. performs the JSON-RPC handshake: initialize -> tools/list -> tools/call,
  3. audits every byte the server wrote to stdout: each line must be one valid
     JSON-RPC 2.0 frame (zero stray prints / log lines).

It also runs two controls:
  * positive: the dummy upstream's `noisy_echo` tool calls print(); stdout must stay clean,
  * negative: a server wrapped in `echo stray; exec ...`; the audit MUST flag that line,
    proving the audit is able to detect pollution at all.

Usage: python scripts/verify_stdio.py [--json] [--skip-ollama]
Exit code 0 only when every check passes.
"""

from __future__ import annotations

import argparse
import json
import shlex
import sqlite3
import sys
import tempfile
import time
import urllib.request
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
import mcp_types as types
from mcp import ClientSession, StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
TAP = str(ROOT / "scripts" / "stdout_tap.py")
DUMMY = str(ROOT / "examples" / "dummy_upstream_server.py")


@dataclass
class Audit:
    lines: int = 0
    valid_frames: int = 0
    invalid: list[str] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return self.lines > 0 and not self.invalid


def audit_stdout(capture: bytes) -> Audit:
    """Every non-empty line must parse as a JSON-RPC 2.0 message."""
    audit = Audit()
    for raw in capture.split(b"\n"):
        if not raw.strip():
            continue
        audit.lines += 1
        line = raw.decode("utf-8", errors="replace")
        try:
            obj = json.loads(line)
            types.jsonrpc_message_adapter.validate_json(line, by_name=False)
            if obj.get("jsonrpc") != "2.0":
                raise ValueError("missing jsonrpc=2.0")
            audit.valid_frames += 1
        except Exception:
            audit.invalid.append(line[:200])
    return audit


CallPlan = Callable[[ClientSession], Awaitable[dict[str, Any]]]


@dataclass
class ServerResult:
    name: str
    command: str
    handshake: bool = False
    server_name: str | None = None
    protocol_version: str | None = None
    tools: list[str] = field(default_factory=list)
    calls: dict[str, Any] = field(default_factory=dict)
    audit: Audit = field(default_factory=Audit)
    error: str | None = None
    seconds: float = 0.0
    expect_pollution: bool = False

    @property
    def passed(self) -> bool:
        if self.expect_pollution:
            return bool(self.audit.invalid)
        return (
            self.handshake
            and self.error is None
            and self.audit.clean
            and all(c.get("ok") for c in self.calls.values())
        )


async def drive(
    name: str, cmd: list[str], plan: CallPlan, *, expect_pollution: bool = False
) -> ServerResult:
    """Spawn `cmd` behind the tap, run the handshake and `plan`, audit stdout."""
    result = ServerResult(name=name, command=shlex.join(cmd), expect_pollution=expect_pollution)
    started = time.perf_counter()
    with tempfile.TemporaryDirectory() as tmp:
        capture = Path(tmp) / "stdout.bin"
        params = StdioServerParameters(command=PY, args=[TAP, str(capture), *cmd], cwd=str(ROOT))
        try:
            with anyio.fail_after(600):
                async with (
                    stdio_client(params) as (read, write),
                    ClientSession(read, write) as session,
                ):
                    init = await session.initialize()
                    result.server_name = init.server_info.name
                    result.protocol_version = init.protocol_version
                    result.handshake = True
                    listed = await session.list_tools()
                    result.tools = [t.name for t in listed.tools]
                    result.calls = await plan(session)
        except Exception as exc:
            result.error = f"{type(exc).__name__}: {exc}"
        await anyio.sleep(0.2)  # let the tap flush the final frames
        result.audit = audit_stdout(capture.read_bytes() if capture.exists() else b"")
    result.seconds = round(time.perf_counter() - started, 2)
    return result


def _text(r: types.CallToolResult) -> str:
    return "\n".join(c.text for c in r.content if isinstance(c, types.TextContent))


async def plan_dummy(s: ClientSession) -> dict[str, Any]:
    r = await s.call_tool("noisy_echo", {"text": "hello"})
    return {"noisy_echo": {"ok": not r.is_error and _text(r) == "hello", "text": _text(r)}}


async def plan_auto_healer(s: ClientSession) -> dict[str, Any]:
    r1 = await s.call_tool("search", {"qeury": "login bug", "limit": "3", "includeArchived": "yes"})
    received = json.loads(_text(r1))["received"] if not r1.is_error else {}
    healed = received == {
        "query": "login bug",
        "limit": 3,
        "include_archived": True,
        "min_score": 0.5,
        "tags": None,
    }
    r2 = await s.call_tool("set_status", {"ticket_id": 1, "status": "active"})
    r3 = await s.call_tool("noisy_echo", {"text": "via proxy"})
    r4 = await s.call_tool("get_healer_telemetry", {"limit": 5})
    telemetry = r4.structured_content or {}
    return {
        "search(healed)": {"ok": healed, "repairs": (r1.meta or {}).get("auto_healer")},
        "set_status(bad enum)": {
            "ok": r2.is_error and "expected one of" in _text(r2) and "\n" not in _text(r2),
            "hint": _text(r2),
        },
        "noisy_echo(via proxy)": {"ok": _text(r3) == "via proxy"},
        "get_healer_telemetry": {
            "ok": telemetry.get("total_calls", 0) >= 3,
            "counts": telemetry.get("counts"),
        },
    }


async def plan_privacy(s: ClientSession) -> dict[str, Any]:
    r1 = await s.call_tool(
        "create_or_update_task", {"task_id": "verify-1", "goal": "Verify stdio purity"}
    )
    await s.call_tool(
        "add_task_fact",
        {
            "task_id": "verify-1",
            "section": "verified_facts",
            "value": "s3cr3t-pa55w0rd",
            "tier": "local_only",
        },
    )
    r2 = await s.call_tool("get_handoff_state", {"task_id": "verify-1"})
    body = _text(r2)
    return {
        "create_or_update_task": {"ok": not r1.is_error},
        "get_handoff_state(cloud)": {
            "ok": not r2.is_error and "s3cr3t-pa55w0rd" not in body and "[SECRET_1]" in body,
        },
    }


async def plan_sql_guard(s: ClientSession) -> dict[str, Any]:
    r1 = await s.call_tool("run_query", {"sql": "SELECT id, email FROM people ORDER BY id"})
    rows = (r1.structured_content or {}).get("rows")
    r2 = await s.call_tool("run_query", {"sql": "DELETE FROM people"})
    return {
        "run_query(redacted)": {"ok": not r1.is_error and rows == [[1, "[REDACTED]"]]},
        "run_query(DELETE rejected)": {"ok": r2.is_error and "Query rejected" in _text(r2)},
    }


def _sql_db(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE people (id INTEGER PRIMARY KEY, email TEXT)")
    conn.execute("INSERT INTO people VALUES (1, 'a@b.example.com')")
    conn.commit()
    conn.close()
    return path


def _ollama_ok(model: str) -> bool:
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=3) as resp:
            names = {m["name"] for m in json.load(resp).get("models", [])}
        return model in names or f"{model}:latest" in names
    except Exception:
        return False


def make_plan_local_batch(model: str, run_batch: bool) -> CallPlan:
    async def plan(s: ClientSession) -> dict[str, Any]:
        r1 = await s.call_tool("get_local_capacity", {"model": model})
        cap = r1.structured_content or {}
        out: dict[str, Any] = {
            "get_local_capacity": {
                "ok": not r1.is_error and cap.get("safe_concurrency", 0) >= 1,
                "accelerator": cap.get("accelerator"),
                "safe_concurrency": cap.get("safe_concurrency"),
            }
        }
        if run_batch:
            r2 = await s.call_tool(
                "run_verified_batch",
                {
                    "items": ["The service is down again", "Great support, thanks!"],
                    "prompt_template": "Classify the sentiment of this message: {item}",
                    "json_schema": {
                        "type": "object",
                        "properties": {"sentiment": {"enum": ["positive", "negative", "neutral"]}},
                        "required": ["sentiment"],
                    },
                    "model": model,
                    "max_tokens": 48,
                },
            )
            summary = r2.structured_content or {}
            out["run_verified_batch"] = {
                "ok": not r2.is_error
                and await anyio.Path(summary.get("output_path", "")).is_file(),
                "counts": summary.get("counts"),
                "output_path": summary.get("output_path"),
            }
        return out

    return plan


async def run_all(skip_ollama: bool, model: str) -> list[ServerResult]:
    tmp = Path(tempfile.mkdtemp(prefix="mcp-verify-"))
    run_batch = not skip_ollama and _ollama_ok(model)
    jobs = [
        ("dummy_upstream (positive control)", [PY, DUMMY], plan_dummy, False),
        (
            "auto_healer",
            [PY, "-m", "mcp_suite.servers.auto_healer", "--db", str(tmp / "h.db"), "--", PY, DUMMY],
            plan_auto_healer,
            False,
        ),
        (
            "privacy_handoff",
            [
                PY,
                "-m",
                "mcp_suite.servers.privacy_handoff",
                "--mode",
                "cloud",
                "--db",
                str(tmp / "p.db"),
            ],
            plan_privacy,
            False,
        ),
        (
            "local_batch",
            [PY, "-m", "mcp_suite.servers.local_batch", "--output-dir", str(tmp / "batches")],
            make_plan_local_batch(model, run_batch),
            False,
        ),
        (
            "sql_guard",
            [PY, "-m", "mcp_suite.servers.sql_guard", "--dsn", str(_sql_db(tmp / "s.db"))],
            plan_sql_guard,
            False,
        ),
        (
            "negative control (echo stray; exec dummy)",
            [
                "/bin/sh",
                "-c",
                f"echo stray-non-jsonrpc-line; exec {shlex.quote(PY)} {shlex.quote(DUMMY)}",
            ],
            plan_dummy,
            True,
        ),
    ]
    return [await drive(n, c, p, expect_pollution=e) for n, c, p, e in jobs]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", help="Emit a JSON report.")
    parser.add_argument("--skip-ollama", action="store_true", help="Skip the live batch call.")
    parser.add_argument("--model", default="my-turbo-qwen", help="Ollama model for the batch call.")
    args = parser.parse_args()
    results = anyio.run(run_all, args.skip_ollama, args.model)

    if args.json:
        print(
            json.dumps(
                [
                    {
                        "server": r.name,
                        "passed": r.passed,
                        "handshake": r.handshake,
                        "server_name": r.server_name,
                        "protocol_version": r.protocol_version,
                        "tools": r.tools,
                        "calls": r.calls,
                        "stdout_lines": r.audit.lines,
                        "valid_jsonrpc_frames": r.audit.valid_frames,
                        "invalid_lines": r.audit.invalid,
                        "error": r.error,
                        "seconds": r.seconds,
                    }
                    for r in results
                ],
                indent=2,
                default=str,
            )
        )
    else:
        print(f"{'server':44} {'result':6} {'handshake':9} {'tools':5} {'frames':>12}  calls")
        for r in results:
            frames = f"{r.audit.valid_frames}/{r.audit.lines}"
            calls = ", ".join(f"{k}={'ok' if v.get('ok') else 'FAIL'}" for k, v in r.calls.items())
            print(
                f"{r.name:44} {'PASS' if r.passed else 'FAIL':6} {r.handshake!s:9} "
                f"{len(r.tools):5} {frames:>12}  {calls}"
            )
            if r.audit.invalid:
                print(f"{'':44} stray stdout: {r.audit.invalid}")
            if r.error:
                print(f"{'':44} error: {r.error}")
    return 0 if all(r.passed for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
