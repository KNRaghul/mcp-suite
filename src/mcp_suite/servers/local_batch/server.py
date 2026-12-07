"""Hardware-aware local batch & schema-verified queue (MCPServer / FastMCP-style tools).

Two ways to run a batch:
* `run_verified_batch` blocks until done, sending MCP progress notifications per item.
* `start_batch` returns a batch_id at once and runs in the background; poll it with
  `get_batch_status`, stop it with `cancel_batch`. Use this when a batch may outlast the
  client's tool-call timeout.
Both persist rows as they finish, so an interrupted batch can be resumed with
`resume_batch_id` (same items), re-running only the missing rows.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
from jsonschema import SchemaError
from jsonschema.validators import validator_for
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from mcp_suite import __version__
from mcp_suite.servers.local_batch.backends import (
    Backend,
    FormatMode,
    OllamaBackend,
    OpenAICompatBackend,
)
from mcp_suite.servers.local_batch.batch import (
    BatchConfig,
    BatchInputError,
    FallbackMode,
    ItemResult,
    ItemStatus,
    batch_paths,
    load_partial,
    new_batch_id,
    read_jsonl,
    run_batch_streaming,
)
from mcp_suite.servers.local_batch.capacity import get_capacity
from mcp_suite.shared.log import get_logger
from mcp_suite.shared.transport import STATIC_LIST_CACHE_HINTS

log = get_logger("local_batch.server")


@dataclass
class BatchServerConfig:
    backend: Literal["ollama", "openai"] = "ollama"
    base_url: str = "http://127.0.0.1:11434"
    api_key: str | None = None
    output_dir: Path = Path("batches")
    default_model: str | None = None
    max_items: int = 1000
    request_timeout_s: float = 300.0
    probe_url: str | None = None  # Ollama URL for /api/ps probing; defaults to base_url

    @property
    def ollama_probe_url(self) -> str:
        return (self.probe_url or self.base_url).rstrip("/").removesuffix("/v1")


# Tool argument types shared by run_verified_batch and start_batch (module level, so
# the SDK can resolve them from the postponed annotations).
ItemsArg = Annotated[
    list[Any], Field(description="Inputs: strings or objects. Objects fill {field} slots.")
]
TemplateArg = Annotated[
    str, Field(description="Prompt with {field} placeholders and/or {item} (whole item).")
]
SchemaArg = Annotated[
    dict[str, Any] | str, Field(description="JSON Schema every output must satisfy.")
]
ModelArg = Annotated[
    str | None, Field(description="Local model name; defaults to the server's model.")
]
FallbackArg = Annotated[
    FallbackMode,
    Field(description="After retries: null_fill (keep valid fields) or flag_anomaly."),
]
RetriesArg = Annotated[int, Field(ge=0, le=5, description="Retries per item.")]
ConcurrencyArg = Annotated[
    int | None, Field(ge=1, le=64, description="Requested parallelism; capped at safe.")
]
TemperatureArg = Annotated[float, Field(ge=0.0, le=2.0)]
MaxTokensArg = Annotated[int, Field(ge=16, le=8192, description="Per-item token cap.")]
FormatArg = Annotated[
    FormatMode,
    Field(description="schema: constrained decoding; json: JSON mode; none: free text."),
]
ResumeArg = Annotated[
    str | None,
    Field(
        description="batch_id of an interrupted batch to finish; pass the same items. "
        "Only rows that never completed are re-run."
    ),
]


# MCP Tasks alignment: job views also carry a spec-shaped `task` object (taskId, status,
# statusMessage, createdAt, lastUpdatedAt, ttl, pollInterval) so Task-aware hosts can read it.
# The v0.2 fields and status names stay as they were.
_TASK_STATUS = {
    "running": "working",
    "done": "completed",
    "failed": "failed",
    "cancelled": "cancelled",
    "interrupted": "failed",
}
POLL_INTERVAL_MS = 1000


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="milliseconds")


def task_object(
    batch_id: str, status: str, message: str, created_at: float, updated_at: float
) -> dict[str, Any]:
    """A 2025-11-25 / 2026-07-28 `Task` view of a batch (ttl null: results are kept on disk)."""
    return {
        "taskId": batch_id,
        "status": _TASK_STATUS[status],
        "statusMessage": message,
        "createdAt": _iso(created_at),
        "lastUpdatedAt": _iso(updated_at),
        "ttl": None,
        "pollInterval": POLL_INTERVAL_MS if status == "running" else None,
    }


@dataclass
class BatchJob:
    """In-memory state of a background batch started with start_batch.

    `updated_at` follows every change to `completed` or `status` (see `__setattr__`).
    """

    batch_id: str
    total: int
    concurrency: int
    started_at: float = field(default_factory=time.time)
    completed: int = 0
    counts: dict[str, int] = field(
        default_factory=lambda: {"ok": 0, "retried_ok": 0, "null_filled": 0, "anomaly": 0}
    )
    status: Literal["running", "done", "failed", "cancelled"] = "running"
    summary: dict[str, Any] | None = None
    error: str | None = None
    task: asyncio.Task[None] | None = None
    note: str | None = None
    updated_at: float = field(default_factory=time.time)

    def __setattr__(self, name: str, value: Any) -> None:
        object.__setattr__(self, name, value)
        if name in ("completed", "status"):
            object.__setattr__(self, "updated_at", time.time())

    def view(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "batch_id": self.batch_id,
            "status": self.status,
            "completed": self.completed,
            "total": self.total,
            "counts": dict(self.counts),
            "concurrency_used": self.concurrency,
            "elapsed_s": round(time.time() - self.started_at, 1),
        }
        if self.summary is not None:
            out["summary"] = self.summary
        if self.error:
            out["error"] = self.error
        if self.note:
            out["note"] = self.note
        if self.status in ("failed", "cancelled"):
            out["resume_hint"] = (
                "call start_batch or run_verified_batch again with the same items and "
                f"resume_batch_id={self.batch_id!r} to finish only the missing rows"
            )
        message = f"{self.completed}/{self.total} items"
        if self.error:
            message += f"; {self.error}"
        out["task"] = task_object(
            self.batch_id, self.status, message, self.started_at, self.updated_at
        )
        return out


@dataclass
class PreparedBatch:
    items: list[Any]
    config: BatchConfig
    concurrency: int
    capacity: dict[str, Any]
    note: str | None


def _make_backend(cfg: BatchServerConfig, client: httpx.AsyncClient) -> Backend:
    if cfg.backend == "openai":
        return OpenAICompatBackend(client, cfg.base_url, cfg.api_key)
    return OllamaBackend(client, cfg.base_url)


def build_server(cfg: BatchServerConfig) -> MCPServer:
    """Create the local batch server."""
    server = MCPServer(
        "local-batch",
        version=__version__,
        cache_hints=STATIC_LIST_CACHE_HINTS,
        instructions=(
            "Run bulk structured-extraction jobs on local models without OOM. Call "
            "get_local_capacity first, then run_verified_batch (blocking, with progress) or "
            "start_batch + get_batch_status (background, for long jobs). Results come back as a "
            "summary, the anomaly list and a JSONL path; page rows with read_batch_results."
        ),
    )
    cfg.output_dir.mkdir(parents=True, exist_ok=True)

    @server.tool()
    async def get_local_capacity(
        model: Annotated[
            str | None, Field(description="Model to plan for (e.g. 'qwen3:4b'); sizes the budget.")
        ] = None,
        max_parallel: Annotated[
            int | None, Field(ge=1, le=64, description="Optional operator ceiling.")
        ] = None,
    ) -> dict[str, Any]:
        """Probe RAM, GPU VRAM (nvidia-smi), loaded Ollama models and return a safe concurrency cap."""
        return await get_capacity(cfg.ollama_probe_url, model, max_parallel)

    jobs: dict[str, BatchJob] = {}

    async def prepare(
        items: list[Any],
        prompt_template: str,
        json_schema: dict[str, Any] | str,
        model: str | None,
        fallback_mode: FallbackMode,
        max_retries: int,
        concurrency: int | None,
        temperature: float,
        max_tokens: int,
        format_mode: FormatMode,
    ) -> PreparedBatch:
        """Validate a batch request and size its concurrency (raises ToolError)."""
        chosen_model = model or cfg.default_model
        if not chosen_model:
            raise ToolError("No model given and the server has no --default-model")
        if not items:
            raise ToolError("items must be a non-empty list")
        if len(items) > cfg.max_items:
            raise ToolError(f"Too many items ({len(items)}); this server allows {cfg.max_items}")
        if isinstance(json_schema, str):
            try:
                json_schema = json.loads(json_schema)
            except ValueError as exc:
                raise ToolError(f"json_schema is a string but not valid JSON: {exc}") from exc
            if not isinstance(json_schema, dict):
                raise ToolError("json_schema must be a JSON object")
        config = BatchConfig(
            model=chosen_model,
            prompt_template=prompt_template,
            json_schema=json_schema,
            fallback_mode=fallback_mode,
            max_retries=max_retries,
            format_mode=format_mode,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        try:  # fail fast (before start_batch returns) on a broken schema
            validator_for(json_schema).check_schema(json_schema)
        except SchemaError as exc:
            raise ToolError(f"json_schema is not a valid JSON Schema: {exc.message}") from exc
        capacity = await get_capacity(cfg.ollama_probe_url, chosen_model)
        safe = int(capacity["safe_concurrency"])
        effective = min(concurrency, safe) if concurrency else safe
        note = (
            f"requested concurrency {concurrency} capped to safe {safe}"
            if concurrency and concurrency > safe
            else None
        )
        return PreparedBatch(items, config, effective, capacity, note)

    async def execute(
        prepared: PreparedBatch,
        batch_id: str | None,
        resume: bool,
        on_progress: Any = None,
    ) -> dict[str, Any]:
        timeout = httpx.Timeout(cfg.request_timeout_s, connect=10.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            try:
                summary = await run_batch_streaming(
                    items=prepared.items,
                    config=prepared.config,
                    backend=_make_backend(cfg, client),
                    concurrency=prepared.concurrency,
                    output_dir=cfg.output_dir,
                    capacity=prepared.capacity,
                    batch_id=batch_id,
                    resume=resume,
                    on_progress=on_progress,
                )
            except BatchInputError as exc:
                raise ToolError(str(exc)) from exc
        if prepared.note:
            summary["note"] = prepared.note
        return summary

    def check_resume_target(resume_batch_id: str | None) -> None:
        if resume_batch_id is None:
            return
        try:
            batch_paths(cfg.output_dir, resume_batch_id)
        except BatchInputError as exc:
            raise ToolError(str(exc)) from exc
        job = jobs.get(resume_batch_id)
        if job is not None and job.status == "running":
            raise ToolError(f"batch {resume_batch_id!r} is still running")

    @server.tool()
    async def run_verified_batch(
        items: ItemsArg,
        prompt_template: TemplateArg,
        json_schema: SchemaArg,
        ctx: Context,
        model: ModelArg = None,
        fallback_mode: FallbackArg = "flag_anomaly",
        max_retries: RetriesArg = 2,
        concurrency: ConcurrencyArg = None,
        temperature: TemperatureArg = 0.0,
        max_tokens: MaxTokensArg = 512,
        format_mode: FormatArg = "schema",
        resume_batch_id: ResumeArg = None,
    ) -> dict[str, Any]:
        """Run schema-verified inference over many items with retries; returns a compact summary.

        Blocks until done and reports progress per item. For long batches prefer start_batch.
        """
        check_resume_target(resume_batch_id)
        prepared = await prepare(
            items,
            prompt_template,
            json_schema,
            model,
            fallback_mode,
            max_retries,
            concurrency,
            temperature,
            max_tokens,
            format_mode,
        )

        async def progress(done: int, total: int, result: ItemResult) -> None:
            await ctx.report_progress(done, total, f"{done}/{total} items (last: {result.status})")

        return await execute(prepared, resume_batch_id, resume_batch_id is not None, progress)

    @server.tool()
    async def start_batch(
        items: ItemsArg,
        prompt_template: TemplateArg,
        json_schema: SchemaArg,
        model: ModelArg = None,
        fallback_mode: FallbackArg = "flag_anomaly",
        max_retries: RetriesArg = 2,
        concurrency: ConcurrencyArg = None,
        temperature: TemperatureArg = 0.0,
        max_tokens: MaxTokensArg = 512,
        format_mode: FormatArg = "schema",
        resume_batch_id: ResumeArg = None,
    ) -> dict[str, Any]:
        """Start a batch in the background and return its batch_id immediately.

        Same arguments as run_verified_batch. Poll with get_batch_status (the final summary
        appears there when status is 'done'); stop with cancel_batch.
        """
        check_resume_target(resume_batch_id)
        prepared = await prepare(
            items,
            prompt_template,
            json_schema,
            model,
            fallback_mode,
            max_retries,
            concurrency,
            temperature,
            max_tokens,
            format_mode,
        )
        batch_id = resume_batch_id or new_batch_id()
        job = BatchJob(batch_id, len(items), prepared.concurrency, note=prepared.note)
        if resume_batch_id is not None:
            _final, partial, _manifest = batch_paths(cfg.output_dir, batch_id)
            for rec in load_partial(partial).values():
                job.completed += 1
                job.counts[rec["status"]] = job.counts.get(rec["status"], 0) + 1

        async def progress(_done: int, _total: int, result: ItemResult) -> None:
            job.completed += 1
            job.counts[result.status] += 1

        async def runner() -> None:
            try:
                job.summary = await execute(
                    prepared, batch_id, resume_batch_id is not None, progress
                )
                job.status = "done"
            except asyncio.CancelledError:
                job.status = "cancelled"
                raise
            except ToolError as exc:
                job.status, job.error = "failed", str(exc)
            except Exception as exc:  # backend crash etc.; rows so far are on disk
                log.exception("background batch %s failed", batch_id)
                job.status, job.error = "failed", f"{type(exc).__name__}: {exc}"

        job.task = asyncio.create_task(runner(), name=f"batch:{batch_id}")
        jobs[batch_id] = job
        return {**job.view(), "poll_with": "get_batch_status"}

    @server.tool()
    def get_batch_status(
        batch_id: Annotated[str, Field(description="batch_id from start_batch.")],
    ) -> dict[str, Any]:
        """Progress of a background batch; includes the full summary once status is 'done'.

        Also reports batches from before a server restart: 'done' if the JSONL exists,
        'interrupted' (resumable) if only partial rows exist.
        """
        job = jobs.get(batch_id)
        if job is not None:
            return job.view()
        try:
            final, partial, manifest = batch_paths(cfg.output_dir, batch_id)
        except BatchInputError as exc:
            raise ToolError(str(exc)) from exc
        if final.is_file():
            rows = read_jsonl(final, 0, 0)
            mtime = final.stat().st_mtime
            return {
                "batch_id": batch_id,
                "status": "done",
                "total": rows["matched"],
                "output_path": str(final),
                "task": task_object(
                    batch_id, "done", f"{rows['matched']} items; results on disk", mtime, mtime
                ),
            }
        if manifest.is_file():
            meta = json.loads(manifest.read_text(encoding="utf-8"))
            total = int(meta.get("total", 0))
            completed = len(load_partial(partial))
            updated = partial.stat().st_mtime if partial.is_file() else manifest.stat().st_mtime
            return {
                "batch_id": batch_id,
                "status": "interrupted",
                "completed": completed,
                "total": total,
                "resume_hint": "call start_batch with the same items and "
                f"resume_batch_id={batch_id!r}",
                "task": task_object(
                    batch_id,
                    "interrupted",
                    f"{completed}/{total} items; interrupted by a server restart, resumable "
                    f"with resume_batch_id={batch_id!r}",
                    float(meta.get("created_at", updated)),
                    updated,
                ),
            }
        raise ToolError(f"Unknown batch_id {batch_id!r}")

    @server.tool()
    async def cancel_batch(
        batch_id: Annotated[str, Field(description="batch_id of a running background batch.")],
    ) -> dict[str, Any]:
        """Stop a background batch. Finished rows are kept, so it can be resumed later."""
        job = jobs.get(batch_id)
        if job is None or job.task is None:
            raise ToolError(f"No background batch {batch_id!r} in this server process")
        if job.status == "running":
            job.task.cancel()
            await asyncio.wait({job.task}, timeout=10)  # let it unwind; never re-raises
            job.status = "cancelled"
        return job.view()

    @server.tool()
    def read_batch_results(
        batch_id: Annotated[str, Field(description="batch_id returned by run_verified_batch.")],
        offset: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=200)] = 20,
        status: Annotated[
            ItemStatus | None, Field(description="Filter: ok, retried_ok, null_filled, anomaly.")
        ] = None,
    ) -> dict[str, Any]:
        """Page through the JSONL rows of a batch (rows of a running batch are marked partial)."""
        root = cfg.output_dir.resolve()
        try:
            final, partial, _manifest = batch_paths(root, batch_id)
        except BatchInputError as exc:
            raise ToolError(str(exc)) from exc
        if final.resolve().parent == root and final.is_file():
            return read_jsonl(final, offset, limit, status)
        if partial.resolve().parent == root and partial.is_file():
            return {**read_jsonl(partial, offset, limit, status), "partial": True}
        raise ToolError(f"Unknown batch_id {batch_id!r}")

    return server
