"""local_batch v0.2: crash-safe streaming, resume, progress and background jobs.

Library-level tests use an in-process scripted backend. Server-level tests run the real
`mcp_suite.servers.local_batch` stdio subprocess against a small HTTP stand-in that speaks the subset of
the Ollama API the server uses, so timing, cancellation and restarts are deterministic and
independent of a live model (the live-Ollama path is covered in test_local_batch_batch.py).
"""

from __future__ import annotations

import asyncio
import json
import re
import socket
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
import pytest
import uvicorn
from mcp import ClientSession, StdioServerParameters, stdio_client
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mcp_suite.servers.local_batch.backends import GenerationRequest
from mcp_suite.servers.local_batch.batch import (
    BatchInputError,
    batch_paths,
    load_partial,
    run_batch_streaming,
)
from tests.conftest import PY, ROOT, sentiment_schema, text_of
from tests.test_local_batch_batch import ScriptedBackend, cfg

GOOD = '{"sentiment": "positive"}'


# ---------------------------------------------------------------- library level
async def test_rows_are_persisted_as_they_finish_and_progress_is_reported(tmp_path: Path) -> None:
    seen: list[tuple[int, int]] = []

    async def progress(done: int, total: int, _r: Any) -> None:
        final, partial, manifest = batch_paths(tmp_path, "b1")
        assert manifest.exists() and not final.exists()
        assert len(load_partial(partial)) == done  # the row hit disk before progress fired
        seen.append((done, total))

    summary = await run_batch_streaming(
        items=["a", "b", "c"],
        config=cfg(),
        backend=ScriptedBackend(lambda _r, _n: GOOD),
        concurrency=2,
        output_dir=tmp_path,
        batch_id="b1",
        on_progress=progress,
    )
    assert seen == [(1, 3), (2, 3), (3, 3)]
    assert summary["counts"]["ok"] == 3
    final, partial, manifest = batch_paths(tmp_path, "b1")
    assert final.exists() and not partial.exists() and not manifest.exists()
    assert [json.loads(x)["index"] for x in final.read_text().splitlines()] == [0, 1, 2]


async def test_interrupted_batch_resumes_only_missing_rows(tmp_path: Path) -> None:
    items = [f"item-{i}" for i in range(6)]

    def responder(_req: GenerationRequest, n: int) -> str:
        if n == 4:
            raise RuntimeError("power cut")  # crash the whole batch mid-way
        return GOOD

    with pytest.raises(RuntimeError, match="power cut"):
        await run_batch_streaming(
            items=items,
            config=cfg(),
            backend=ScriptedBackend(responder),
            concurrency=1,
            output_dir=tmp_path,
            batch_id="b2",
        )
    _final, partial, _manifest = batch_paths(tmp_path, "b2")
    on_disk = sorted(load_partial(partial))
    assert on_disk[:3] == [0, 1, 2] and 3 not in on_disk  # item 3 crashed, never persisted
    partial.write_text(partial.read_text() + '{"index": 3, "stat')  # torn last write

    backend = ScriptedBackend(lambda _r, _n: GOOD)
    summary = await run_batch_streaming(
        items=items,
        config=cfg(),
        backend=backend,
        concurrency=2,
        output_dir=tmp_path,
        batch_id="b2",
        resume=True,
    )
    assert summary["resumed_items"] == len(on_disk) and summary["counts"]["ok"] == 6
    rerun = sorted(re.findall(r"item-\d", c.prompt)[0] for c in backend.calls)
    assert rerun == [f"item-{i}" for i in range(6) if i not in on_disk]


async def test_resume_rejects_changed_items_finished_and_unknown_batches(tmp_path: Path) -> None:
    backend = ScriptedBackend(lambda _r, _n: GOOD)
    kw: dict[str, Any] = {"config": cfg(), "backend": backend, "concurrency": 1}
    await run_batch_streaming(items=["x"], output_dir=tmp_path, batch_id="done", **kw)
    with pytest.raises(BatchInputError, match="already finished"):
        await run_batch_streaming(
            items=["x"], output_dir=tmp_path, batch_id="done", resume=True, **kw
        )
    with pytest.raises(BatchInputError, match="No interrupted batch"):
        await run_batch_streaming(
            items=["x"], output_dir=tmp_path, batch_id="nope", resume=True, **kw
        )
    _f, _p, manifest = batch_paths(tmp_path, "changed")
    manifest.write_text(json.dumps({"items_sha256": "0" * 64, "total": 1}))
    with pytest.raises(BatchInputError, match="items differ"):
        await run_batch_streaming(
            items=["y"], output_dir=tmp_path, batch_id="changed", resume=True, **kw
        )
    with pytest.raises(BatchInputError, match="Invalid batch_id"):
        batch_paths(tmp_path, "../escape")


# ---------------------------------------------------------------- server level (stdio)
class FakeOllama:
    """Real HTTP server speaking /api/version|ps|tags|generate, with a per-request delay."""

    def __init__(self, delay: float) -> None:
        self.delay = delay
        self.port = _free_port()

        async def version(_: Request) -> JSONResponse:
            return JSONResponse({"version": "0.0-test"})

        async def ps(_: Request) -> JSONResponse:
            return JSONResponse({"models": []})

        async def tags(_: Request) -> JSONResponse:
            return JSONResponse({"models": [{"name": "fake:1b", "size": 50 * 2**20}]})

        async def generate(_: Request) -> JSONResponse:
            await asyncio.sleep(self.delay)
            return JSONResponse({"response": GOOD, "done": True})

        app = Starlette(
            routes=[
                Route("/api/version", version),
                Route("/api/ps", ps),
                Route("/api/tags", tags),
                Route("/api/generate", generate, methods=["POST"]),
            ]
        )
        config = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_config=None)
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def fake_ollama() -> Iterator[FakeOllama]:
    fake = FakeOllama(delay=0.25)
    fake.thread.start()
    deadline = time.monotonic() + 10
    while not fake.server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    yield fake
    fake.server.should_exit = True
    fake.thread.join(timeout=10)


@asynccontextmanager
async def batch_server(url: str, out: Path) -> AsyncIterator[ClientSession]:
    args = ["-m", "mcp_suite.servers.local_batch", "--base-url", url, "--default-model", "fake:1b"]
    params = StdioServerParameters(
        command=PY, args=[*args, "--output-dir", str(out)], cwd=str(ROOT)
    )
    async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
        await session.initialize()
        yield session


def _job_args(n: int) -> dict[str, Any]:
    return {
        "items": [f"review {i}" for i in range(n)],
        "prompt_template": "Sentiment: {item}",
        "json_schema": sentiment_schema(),
        "concurrency": 1,
    }


async def _wait_status(session: ClientSession, batch_id: str, want: str) -> dict[str, Any]:
    with anyio.fail_after(30):
        while True:
            res = await session.call_tool("get_batch_status", {"batch_id": batch_id})
            assert not res.is_error, text_of(res)
            status = res.structured_content
            assert status is not None
            if status["status"] == want:
                return dict(status)
            await anyio.sleep(0.1)


async def test_run_verified_batch_sends_progress(fake_ollama: FakeOllama, tmp_path: Path) -> None:
    updates: list[tuple[float, float | None, str | None]] = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        updates.append((progress, total, message))

    async with batch_server(fake_ollama.url, tmp_path) as session:
        res = await session.call_tool(
            "run_verified_batch", _job_args(3), progress_callback=on_progress
        )
        assert not res.is_error, text_of(res)
        assert res.structured_content["counts"]["ok"] == 3
    assert [u[:2] for u in updates] == [(1, 3), (2, 3), (3, 3)]
    assert updates[-1][2] == "3/3 items (last: ok)"


async def test_start_batch_runs_in_background_and_reports_summary(
    fake_ollama: FakeOllama, tmp_path: Path
) -> None:
    async with batch_server(fake_ollama.url, tmp_path) as session:
        started = time.monotonic()
        res = await session.call_tool("start_batch", _job_args(4))
        assert time.monotonic() - started < 0.9  # returned before 4 x 0.25s of inference
        job = res.structured_content
        assert job is not None and job["status"] == "running" and job["total"] == 4
        assert job["task"]["status"] == "working" and job["task"]["pollInterval"] == 1000
        assert job["task"]["taskId"] == job["batch_id"] and job["task"]["ttl"] is None
        done = await _wait_status(session, job["batch_id"], "done")
        assert done["completed"] == 4 and done["counts"]["ok"] == 4
        assert done["summary"]["output_path"].endswith(f"{job['batch_id']}.jsonl")
        rows = await session.call_tool("read_batch_results", {"batch_id": job["batch_id"]})
        assert rows.structured_content["returned"] == 4


async def test_cancel_then_resume_after_restart(fake_ollama: FakeOllama, tmp_path: Path) -> None:
    args = _job_args(8)
    async with batch_server(fake_ollama.url, tmp_path) as session:
        job = (await session.call_tool("start_batch", args)).structured_content
        assert job is not None
        batch_id = job["batch_id"]
        with anyio.fail_after(20):
            while True:
                status = (
                    await session.call_tool("get_batch_status", {"batch_id": batch_id})
                ).structured_content
                assert status is not None
                if status["completed"] >= 2:
                    break
                await anyio.sleep(0.05)
        partial_rows = await session.call_tool("read_batch_results", {"batch_id": batch_id})
        assert partial_rows.structured_content["partial"] is True
        cancelled = (
            await session.call_tool("cancel_batch", {"batch_id": batch_id})
        ).structured_content
        assert cancelled is not None and cancelled["status"] == "cancelled"
        assert "resume_batch_id" in cancelled["resume_hint"]
        assert cancelled["task"]["status"] == "cancelled"
        assert cancelled["task"]["taskId"] == batch_id
        assert cancelled["task"]["pollInterval"] is None
        done_before = cancelled["completed"]
        assert 2 <= done_before < 8

    # New server process: the in-memory job is gone but the batch is discoverable on disk.
    async with batch_server(fake_ollama.url, tmp_path) as session:
        status = (
            await session.call_tool("get_batch_status", {"batch_id": batch_id})
        ).structured_content
        assert status is not None and status["status"] == "interrupted"
        assert status["completed"] == done_before and status["total"] == 8
        task = status["task"]
        assert task["status"] == "failed" and "resumable" in task["statusMessage"]
        assert task["createdAt"] <= task["lastUpdatedAt"]
        mismatch = await session.call_tool(
            "start_batch", {**_job_args(7), "resume_batch_id": batch_id}
        )
        assert not mismatch.is_error  # accepted, then fails in the background
        failed = await _wait_status(session, batch_id, "failed")
        assert "items differ" in failed["error"]
        resumed = await session.call_tool("start_batch", {**args, "resume_batch_id": batch_id})
        assert not resumed.is_error, text_of(resumed)
        done = await _wait_status(session, batch_id, "done")
        assert done["summary"]["resumed_items"] == done_before
        assert done["summary"]["counts"]["ok"] == 8
        assert done["task"]["status"] == "completed"
        assert done["task"]["statusMessage"] == "8/8 items"
        indices = [
            json.loads(line)["index"]
            for line in (tmp_path / f"{batch_id}.jsonl").read_text().splitlines()
        ]
        assert indices == list(range(8))


async def test_job_tools_reject_bad_input(fake_ollama: FakeOllama, tmp_path: Path) -> None:
    async with batch_server(fake_ollama.url, tmp_path) as session:
        bad_schema = await session.call_tool(
            "start_batch", {**_job_args(1), "json_schema": {"type": "nonsense"}}
        )
        assert bad_schema.is_error and "not a valid JSON Schema" in text_of(bad_schema)
        unknown = await session.call_tool("get_batch_status", {"batch_id": "batch-missing"})
        assert unknown.is_error and "Unknown batch_id" in text_of(unknown)
        traversal = await session.call_tool("read_batch_results", {"batch_id": "../../etc/passwd"})
        assert traversal.is_error
        no_job = await session.call_tool("cancel_batch", {"batch_id": "batch-missing"})
        assert no_job.is_error
