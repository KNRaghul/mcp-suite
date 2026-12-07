"""Schema-verified batch inference with bounded concurrency, retries and deterministic fallback.

Per item:
  render prompt -> generate -> strip <think>/code fences -> json.loads -> jsonschema validate
  on failure: retry (up to `max_retries`) with the validation error fed back to the model
  after the last failure: fallback
      null_fill    -> keep each top-level property that individually validates, null the rest
      flag_anomaly -> output null, status "anomaly"

All results are written to a JSONL artifact; the caller only receives a compact summary,
the anomaly list and the artifact path.

`run_batch_streaming` (v0.2) is the crash-safe variant used by the server: each finished
item is appended to ``<batch_id>.jsonl.partial`` immediately, a ``<batch_id>.meta.json``
manifest pins the exact items, progress is reported per item, and an interrupted batch can
be resumed (only the missing items are re-run). On completion the sorted final JSONL is
written atomically and the partial + manifest are removed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from jsonschema import Draft202012Validator, SchemaError
from jsonschema.exceptions import best_match
from jsonschema.validators import validator_for

from mcp_suite.servers.local_batch.backends import (
    Backend,
    BackendError,
    FormatMode,
    GenerationRequest,
)
from mcp_suite.shared.log import get_logger

log = get_logger("local_batch.batch")

FallbackMode = Literal["null_fill", "flag_anomaly"]
ItemStatus = Literal["ok", "retried_ok", "null_filled", "anomaly"]

_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL | re.IGNORECASE)
MAX_ANOMALIES_RETURNED = 25
BATCH_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")


class BatchInputError(ValueError):
    """The batch request itself is invalid (bad schema, empty items, ...)."""


@dataclass
class BatchConfig:
    model: str
    prompt_template: str
    json_schema: dict[str, Any]
    fallback_mode: FallbackMode = "flag_anomaly"
    max_retries: int = 2
    format_mode: FormatMode = "schema"
    temperature: float = 0.0
    max_tokens: int = 512
    append_schema_hint: bool = True


@dataclass
class ItemResult:
    index: int
    input: Any
    status: ItemStatus
    output: Any
    attempts: int
    errors: list[str] = field(default_factory=list)
    latency_ms: float = 0.0
    raw_last: str | None = None

    def record(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "status": self.status,
            "output": self.output,
            "attempts": self.attempts,
            "errors": self.errors,
            "latency_ms": round(self.latency_ms, 1),
            "input": self.input,
            "raw_last": self.raw_last if self.status in ("null_filled", "anomaly") else None,
        }

    @classmethod
    def from_record(cls, rec: dict[str, Any]) -> ItemResult:
        """Rebuild a result from one JSONL row (used when resuming a batch)."""
        return cls(
            index=int(rec["index"]),
            input=rec.get("input"),
            status=rec["status"],
            output=rec.get("output"),
            attempts=int(rec.get("attempts", 0)),
            errors=list(rec.get("errors") or []),
            latency_ms=float(rec.get("latency_ms") or 0.0),
            raw_last=rec.get("raw_last"),
        )


def render_prompt(template: str, item: Any) -> str:
    """Substitute `{field}` from a dict item and `{item}` with the whole item.

    Only `{identifier}` placeholders are touched, so literal JSON braces in templates are safe.
    Raises KeyError naming the first placeholder the item cannot fill.
    """
    values: dict[str, str] = {
        "item": item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
    }
    if isinstance(item, dict):
        for k, v in item.items():
            values[str(k)] = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)

    def sub(m: re.Match[str]) -> str:
        key = m.group(1)
        if key not in values:
            raise KeyError(key)
        return values[key]

    return _PLACEHOLDER.sub(sub, template)


def parse_model_json(raw: str) -> Any:
    """Strip reasoning blocks and markdown fences, then parse JSON (raises ValueError)."""
    text = _THINK.sub("", raw).strip()
    fence = _FENCE.match(text)
    if fence:
        text = fence.group(1).strip()
    return json.loads(text)


def null_fill(schema: dict[str, Any], candidate: Any) -> dict[str, Any] | None:
    """Deterministic fallback: keep top-level properties that validate on their own, null the rest."""
    props: dict[str, Any] = schema.get("properties") or {}
    if not props:
        return None
    source = candidate if isinstance(candidate, dict) else {}
    filled: dict[str, Any] = {}
    for name, sub_schema in props.items():
        value = source.get(name)
        ok = name in source and not list(Draft202012Validator(sub_schema).iter_errors(value))
        filled[name] = value if ok else None
    return filled


def _schema_hint(schema: dict[str, Any]) -> str:
    return (
        "\n\nRespond with ONLY a JSON value (no prose, no markdown) that validates against "
        f"this JSON Schema:\n{json.dumps(schema, separators=(',', ':'))}"
    )


class BatchRunner:
    """Runs one batch against a backend under an asyncio.Semaphore."""

    def __init__(self, backend: Backend, config: BatchConfig, concurrency: int) -> None:
        try:
            cls = validator_for(config.json_schema)
            cls.check_schema(config.json_schema)
        except SchemaError as exc:
            raise BatchInputError(f"json_schema is not a valid JSON Schema: {exc.message}") from exc
        if config.max_retries < 0:
            raise BatchInputError("max_retries must be >= 0")
        self.validator = cls(config.json_schema)
        self.backend = backend
        self.config = config
        self.concurrency = max(1, concurrency)
        self.semaphore = asyncio.Semaphore(self.concurrency)
        self.in_flight = 0
        self.peak_in_flight = 0

    def _check(self, raw: str) -> tuple[Any, str | None]:
        try:
            parsed = parse_model_json(raw)
        except ValueError as exc:
            snippet = raw.strip().replace("\n", " ")[:80]
            return None, f"invalid_json: {exc.__class__.__name__}: {exc} (got {snippet!r})"
        error = best_match(self.validator.iter_errors(parsed))
        if error is not None:
            path = "/".join(str(p) for p in error.absolute_path) or "<root>"
            return parsed, f"schema_mismatch at {path}: {error.message[:200]}"
        return parsed, None

    async def run_item(self, index: int, item: Any) -> ItemResult:
        cfg = self.config
        started = time.perf_counter()
        try:
            base_prompt = render_prompt(cfg.prompt_template, item)
        except KeyError as exc:
            return ItemResult(
                index, item, "anomaly", None, 0, [f"template_error: missing field {exc}"]
            )
        if cfg.append_schema_hint:
            base_prompt += _schema_hint(cfg.json_schema)

        errors: list[str] = []
        last_parsed: Any = None
        raw = ""
        prompt = base_prompt
        attempts = 0
        async with self.semaphore:
            self.in_flight += 1
            self.peak_in_flight = max(self.peak_in_flight, self.in_flight)
            try:
                for attempt in range(1, cfg.max_retries + 2):
                    attempts = attempt
                    try:
                        raw = await self.backend.generate(
                            GenerationRequest(
                                model=cfg.model,
                                prompt=prompt,
                                json_schema=cfg.json_schema,
                                format_mode=cfg.format_mode,
                                temperature=cfg.temperature,
                                max_tokens=cfg.max_tokens,
                            )
                        )
                    except BackendError as exc:
                        errors.append(f"backend_error: {exc}")
                        continue
                    parsed, problem = self._check(raw)
                    if problem is None:
                        status: ItemStatus = "ok" if attempt == 1 else "retried_ok"
                        return ItemResult(
                            index,
                            item,
                            status,
                            parsed,
                            attempt,
                            errors,
                            (time.perf_counter() - started) * 1000,
                        )
                    errors.append(problem)
                    if parsed is not None:
                        last_parsed = parsed
                    prompt = (
                        f"{base_prompt}\n\nYour previous reply was rejected ({problem}). "
                        "Reply again with ONLY the corrected JSON."
                    )
            finally:
                self.in_flight -= 1

        latency = (time.perf_counter() - started) * 1000
        if cfg.fallback_mode == "null_fill":
            filled = null_fill(cfg.json_schema, last_parsed)
            return ItemResult(index, item, "null_filled", filled, attempts, errors, latency, raw)
        return ItemResult(index, item, "anomaly", None, attempts, errors, latency, raw)


def write_jsonl(results: list[ItemResult], output_dir: Path, batch_id: str) -> Path:
    """Atomically write one JSON object per item to `<output_dir>/<batch_id>.jsonl`."""
    output_dir.mkdir(parents=True, exist_ok=True)
    final = output_dir / f"{batch_id}.jsonl"
    fd, tmp = tempfile.mkstemp(dir=output_dir, prefix=f".{batch_id}.", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        for result in sorted(results, key=lambda r: r.index):
            fh.write(json.dumps(result.record(), ensure_ascii=False) + "\n")
    os.replace(tmp, final)
    return final


def read_jsonl(
    path: Path, offset: int = 0, limit: int = 20, status: ItemStatus | None = None
) -> dict[str, Any]:
    """Page through a batch artifact, optionally filtering by item status."""
    rows: list[dict[str, Any]] = []
    matched = 0
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            record = json.loads(line)
            if status and record.get("status") != status:
                continue
            if matched >= offset and len(rows) < limit:
                rows.append(record)
            matched += 1
    return {
        "path": str(path),
        "offset": offset,
        "returned": len(rows),
        "matched": matched,
        "rows": rows,
    }


# --------------------------------------------------------------------------- v0.2 streaming
ProgressFn = Callable[[int, int, ItemResult], Awaitable[None]]


def new_batch_id() -> str:
    return f"batch-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"


def batch_paths(output_dir: Path, batch_id: str) -> tuple[Path, Path, Path]:
    """(final .jsonl, in-progress .jsonl.partial, .meta.json manifest) for a batch id."""
    if not BATCH_ID_RE.match(batch_id):
        raise BatchInputError(f"Invalid batch_id {batch_id!r}")
    return (
        output_dir / f"{batch_id}.jsonl",
        output_dir / f"{batch_id}.jsonl.partial",
        output_dir / f"{batch_id}.meta.json",
    )


def items_digest(items: list[Any]) -> str:
    """Stable fingerprint of the item list, so a resume can't silently mix different inputs."""
    blob = json.dumps(items, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def load_partial(path: Path) -> dict[int, dict[str, Any]]:
    """Rows already finished in a partial file; a truncated last line (crash) is ignored."""
    done: dict[int, dict[str, Any]] = {}
    if not path.exists():
        return done
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and isinstance(rec.get("index"), int):
                done[rec["index"]] = rec
    return done


def build_summary(
    *,
    results: list[ItemResult],
    batch_id: str,
    backend_name: str,
    config: BatchConfig,
    concurrency: int,
    peak_in_flight: int,
    elapsed_s: float,
    output_path: Path,
    capacity: dict[str, Any] | None,
) -> dict[str, Any]:
    """The compact summary handed back to the calling LLM."""
    total = len(results)
    counts = {s: 0 for s in ("ok", "retried_ok", "null_filled", "anomaly")}
    for r in results:
        counts[r.status] += 1
    anomalies = [
        {
            "index": r.index,
            "status": r.status,
            "attempts": r.attempts,
            "last_error": r.errors[-1] if r.errors else None,
        }
        for r in results
        if r.status in ("null_filled", "anomaly")
    ]
    latencies = [r.latency_ms for r in results if r.attempts]
    summary: dict[str, Any] = {
        "batch_id": batch_id,
        "backend": backend_name,
        "model": config.model,
        "total": total,
        "counts": counts,
        "success_rate": round((counts["ok"] + counts["retried_ok"]) / total, 4) if total else 0.0,
        "total_attempts": sum(r.attempts for r in results),
        "concurrency_used": concurrency,
        "peak_in_flight": peak_in_flight,
        "elapsed_s": round(elapsed_s, 2),
        "avg_item_latency_ms": round(sum(latencies) / len(latencies), 1) if latencies else None,
        "fallback_mode": config.fallback_mode,
        "output_path": str(output_path),
        "anomalies": anomalies[:MAX_ANOMALIES_RETURNED],
        "anomalies_truncated": len(anomalies) > MAX_ANOMALIES_RETURNED,
    }
    if capacity is not None:
        summary["safe_concurrency"] = capacity.get("safe_concurrency")
        summary["accelerator"] = capacity.get("accelerator")
    return summary


def _prepare_batch_files(
    items: list[Any],
    config: BatchConfig,
    backend_name: str,
    batch_id: str,
    output_dir: Path,
    final: Path,
    partial: Path,
    manifest: Path,
    resume: bool,
) -> dict[int, ItemResult]:
    """Write the manifest for a new batch, or validate it and load finished rows on resume."""
    output_dir.mkdir(parents=True, exist_ok=True)
    digest = items_digest(items)
    if not resume:
        manifest.write_text(
            json.dumps(
                {
                    "batch_id": batch_id,
                    "created_at": time.time(),
                    "items_sha256": digest,
                    "total": len(items),
                    "model": config.model,
                    "backend": backend_name,
                }
            ),
            encoding="utf-8",
        )
        partial.unlink(missing_ok=True)
        return {}
    if final.exists():
        raise BatchInputError(
            f"batch {batch_id!r} already finished; page through it with read_batch_results"
        )
    if not manifest.exists():
        raise BatchInputError(f"No interrupted batch {batch_id!r} to resume")
    meta = json.loads(manifest.read_text(encoding="utf-8"))
    if meta.get("items_sha256") != digest:
        raise BatchInputError(
            f"items differ from those of batch {batch_id!r}; resend exactly the same list"
        )
    return {
        i: ItemResult.from_record(rec)
        for i, rec in load_partial(partial).items()
        if 0 <= i < len(items)
    }


async def run_batch_streaming(
    *,
    items: list[Any],
    config: BatchConfig,
    backend: Backend,
    concurrency: int,
    output_dir: Path,
    capacity: dict[str, Any] | None = None,
    batch_id: str | None = None,
    resume: bool = False,
    on_progress: ProgressFn | None = None,
) -> dict[str, Any]:
    """Crash-safe batch: rows are persisted as they finish; `resume=True` skips finished rows."""
    if not items:
        raise BatchInputError("items must be a non-empty list")
    runner = BatchRunner(backend, config, concurrency)
    batch_id = batch_id or new_batch_id()
    final, partial, manifest = batch_paths(output_dir, batch_id)
    finished = _prepare_batch_files(
        items, config, backend.name, batch_id, output_dir, final, partial, manifest, resume
    )
    total = len(items)
    completed = len(finished)
    started = time.perf_counter()
    with partial.open("a", encoding="utf-8") as fh:

        async def one(index: int, item: Any) -> ItemResult:
            nonlocal completed
            result = await runner.run_item(index, item)
            fh.write(json.dumps(result.record(), ensure_ascii=False) + "\n")
            fh.flush()
            completed += 1
            if on_progress is not None:
                await on_progress(completed, total, result)
            return result

        tasks = [
            asyncio.ensure_future(one(i, it)) for i, it in enumerate(items) if i not in finished
        ]
        try:
            fresh = await asyncio.gather(*tasks)
        except BaseException:
            # Stop siblings before the file closes, so nothing writes after a failure/cancel.
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
    elapsed = time.perf_counter() - started
    results = sorted([*finished.values(), *fresh], key=lambda r: r.index)
    path = write_jsonl(results, output_dir, batch_id)
    partial.unlink(missing_ok=True)
    manifest.unlink(missing_ok=True)
    summary = build_summary(
        results=results,
        batch_id=batch_id,
        backend_name=backend.name,
        config=config,
        concurrency=runner.concurrency,
        peak_in_flight=runner.peak_in_flight,
        elapsed_s=elapsed,
        output_path=path,
        capacity=capacity,
    )
    if resume:
        summary["resumed_items"] = len(finished)
    log.info(
        "batch %s: %d items (%d resumed) in %.1fs -> %s",
        batch_id,
        total,
        len(finished),
        elapsed,
        path,
    )
    return summary
