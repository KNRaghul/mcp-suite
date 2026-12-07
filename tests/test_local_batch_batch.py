"""run_verified_batch: live Ollama by default, plus scripted-backend state-machine tests.

Live tests (marked `live_ollama`) run against the local Ollama and skip only when it, or the
model ($LIVE_OLLAMA_MODEL, default my-turbo-qwen), is unavailable. Outcomes that a real model
cannot be made to produce on demand (fail-then-succeed retries, exact interleaving) are covered
with an in-process scripted Backend; that is not a mock of Ollama's HTTP API, it exercises
the runner directly.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from jsonschema import Draft202012Validator

from mcp_suite.servers.local_batch.backends import (
    GenerationRequest,
    OllamaBackend,
    OpenAICompatBackend,
)
from mcp_suite.servers.local_batch.batch import (
    BatchConfig,
    BatchInputError,
    BatchRunner,
    null_fill,
    parse_model_json,
    read_jsonl,
    render_prompt,
    run_batch_streaming,
)
from tests.conftest import OLLAMA_URL, sentiment_schema, stdio_session

REVIEWS = [
    {"text": "Absolutely love it, best purchase this year"},
    {"text": "Broke after two days, total waste of money"},
    {"text": "Arrived on Tuesday in a cardboard box"},
    {"text": "Fantastic support team, solved it in minutes"},
]


def lines(path: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Path(path).read_text().splitlines()]


async def run_live(
    model: str, tmp_path: Path, items: list[Any], concurrency: int = 2, **cfg: Any
) -> dict[str, Any]:
    config = BatchConfig(model=model, **cfg)
    async with httpx.AsyncClient(timeout=httpx.Timeout(300, connect=10)) as client:
        return await run_batch_streaming(
            items=items,
            config=config,
            backend=OllamaBackend(client, OLLAMA_URL),
            concurrency=concurrency,
            output_dir=tmp_path,
        )


# ====================================================================== live Ollama
@pytest.mark.live_ollama
async def test_live_valid_json_batch_and_artifact(ollama_model: str, tmp_path: Path) -> None:
    summary = await run_live(
        ollama_model,
        tmp_path,
        REVIEWS,
        prompt_template="Classify the sentiment of this product review: {text}",
        json_schema=sentiment_schema(),
        max_tokens=48,
    )
    assert summary["total"] == 4
    assert summary["counts"]["ok"] + summary["counts"]["retried_ok"] == 4, summary
    assert summary["anomalies"] == []
    rows = lines(summary["output_path"])
    assert [r["index"] for r in rows] == [0, 1, 2, 3]
    validator = Draft202012Validator(sentiment_schema())
    for row in rows:
        assert not list(validator.iter_errors(row["output"]))
    assert rows[0]["output"]["sentiment"] == "positive"
    assert rows[1]["output"]["sentiment"] == "negative"
    # The summary handed to the LLM stays small; full rows live only in the artifact.
    assert "output" not in json.dumps(summary["anomalies"])


@pytest.mark.live_ollama
async def test_live_malformed_json_triggers_retry_then_anomaly(
    ollama_model: str, tmp_path: Path
) -> None:
    # Free-text mode with no schema hint: the model writes prose, which is not JSON.
    summary = await run_live(
        ollama_model,
        tmp_path,
        [{"name": "Alice"}, {"name": "Bob"}],
        prompt_template="Write one short friendly sentence greeting {name}. Plain text only.",
        json_schema={
            "type": "object",
            "properties": {"greeting": {"type": "string"}},
            "required": ["greeting"],
        },
        format_mode="none",
        append_schema_hint=False,
        max_retries=1,
        max_tokens=40,
        fallback_mode="flag_anomaly",
    )
    assert summary["counts"]["anomaly"] == 2
    assert summary["total_attempts"] == 4  # 1 try + 1 retry each
    for row in lines(summary["output_path"]):
        assert row["attempts"] == 2
        assert row["output"] is None
        assert row["errors"][0].startswith(("invalid_json", "schema_mismatch"))
        assert any(e.startswith("invalid_json") for e in row["errors"]), row["errors"]
        assert row["raw_last"]  # the offending raw text is kept for debugging


CLASSIFY_WITH_CODE = (
    'Classify: {text}\nReturn JSON like {"sentiment": "positive|negative|neutral", '
    '"ticket_code": "any short code"}'
)


@pytest.mark.live_ollama
@pytest.mark.parametrize("fallback", ["null_fill", "flag_anomaly"])
async def test_live_schema_mismatch_triggers_fallback(
    ollama_model: str, tmp_path: Path, fallback: str
) -> None:
    schema = {
        "type": "object",
        "properties": {
            "sentiment": {"type": "string", "enum": ["positive", "negative", "neutral"]},
            # Unsatisfiable, and no error message can reveal a passing value.
            "ticket_code": {"type": "string", "minLength": 1, "maxLength": 0},
        },
        "required": ["sentiment", "ticket_code"],
    }
    summary = await run_live(
        ollama_model,
        tmp_path,
        [{"text": "I love this keyboard"}],
        prompt_template=CLASSIFY_WITH_CODE,
        json_schema=schema,
        format_mode="json",
        append_schema_hint=False,
        max_retries=1,
        max_tokens=60,
        fallback_mode=fallback,
    )
    row = lines(summary["output_path"])[0]
    assert row["attempts"] == 2
    assert all("schema_mismatch" in e for e in row["errors"]), row["errors"]
    if fallback == "null_fill":
        assert row["status"] == "null_filled"
        assert row["output"]["ticket_code"] is None  # invalid field nulled
        assert row["output"]["sentiment"] == "positive"  # valid field kept
        assert summary["counts"]["null_filled"] == 1
    else:
        assert row["status"] == "anomaly"
        assert row["output"] is None
        assert summary["anomalies"][0]["index"] == 0


@pytest.mark.live_ollama
async def test_live_retry_feedback_lets_model_self_correct(
    ollama_model: str, tmp_path: Path
) -> None:
    # The first answer cannot know the required code; the retry prompt carries the validator's
    # message (which names the expected value), and the model fixes its output.
    code = "K-7f3a91c2"  # fixed: unguessable from the prompt, but a stable prompt at temperature 0
    schema = {
        "type": "object",
        "properties": {
            "sentiment": {"type": "string", "enum": ["positive", "negative", "neutral"]},
            "ticket_code": {"type": "string", "const": code},
        },
        "required": ["sentiment", "ticket_code"],
    }
    summary = await run_live(
        ollama_model,
        tmp_path,
        [{"text": "I love this keyboard"}],
        prompt_template=CLASSIFY_WITH_CODE,
        json_schema=schema,
        format_mode="json",
        append_schema_hint=False,
        max_retries=3,
        max_tokens=60,
    )
    row = lines(summary["output_path"])[0]
    assert row["status"] == "retried_ok", row
    assert row["attempts"] >= 2
    assert row["errors"][0].startswith("schema_mismatch at ticket_code")
    assert row["output"]["ticket_code"] == code


@pytest.mark.live_ollama
async def test_live_concurrency_is_bounded(ollama_model: str, tmp_path: Path) -> None:
    summary = await run_live(
        ollama_model,
        tmp_path,
        REVIEWS,
        concurrency=2,
        prompt_template="Sentiment of: {text}",
        json_schema=sentiment_schema(),
        max_tokens=32,
    )
    assert summary["concurrency_used"] == 2
    assert summary["peak_in_flight"] == 2  # 4 items, cap 2: saturated but never exceeded


@pytest.mark.live_ollama
async def test_live_openai_compatible_backend_via_ollama_v1(ollama_model: str) -> None:
    # Thinking models on Ollama's /v1 spend tokens on reasoning before the JSON: allow headroom.
    async with httpx.AsyncClient(timeout=httpx.Timeout(300, connect=10)) as client:
        backend = OpenAICompatBackend(client, f"{OLLAMA_URL}/v1")
        raw = await backend.generate(
            GenerationRequest(
                model=ollama_model,
                prompt="Classify the sentiment of: 'I love this phone'. Reply JSON.",
                json_schema=sentiment_schema(),
                format_mode="schema",
                temperature=0.0,
                max_tokens=1500,
            )
        )
    assert parse_model_json(raw)["sentiment"] == "positive"


@pytest.mark.live_ollama
async def test_live_batch_tool_over_stdio_and_paging(ollama_model: str, tmp_path: Path) -> None:
    args = [
        "-m",
        "mcp_suite.servers.local_batch",
        "--output-dir",
        str(tmp_path),
        "--default-model",
        ollama_model,
    ]
    async with stdio_session(args) as session:
        result = await session.call_tool(
            "run_verified_batch",
            {
                "items": ["Terrible, it never arrived", "Works perfectly"],
                "prompt_template": "Sentiment of this review: {item}",
                "json_schema": json.dumps(sentiment_schema()),  # stringified schema is accepted
                "concurrency": 64,  # above the safe cap -> capped
                "max_tokens": 32,
            },
        )
        assert not result.is_error
        summary = result.structured_content
        assert summary is not None
        assert summary["concurrency_used"] <= summary["safe_concurrency"]
        assert "capped to safe" in summary["note"]
        assert Path(summary["output_path"]).parent == tmp_path

        page = await session.call_tool(
            "read_batch_results", {"batch_id": summary["batch_id"], "limit": 1}
        )
        assert page.structured_content["returned"] == 1
        assert page.structured_content["matched"] == 2

        traversal = await session.call_tool("read_batch_results", {"batch_id": "../../etc/passwd"})
        assert traversal.is_error


# ====================================================================== scripted backend
class ScriptedBackend:
    """In-process Backend returning queued responses; tracks concurrent calls."""

    name = "scripted"
    base_url = "memory://"

    def __init__(
        self, responder: Callable[[GenerationRequest, int], str], delay: float = 0.0
    ) -> None:
        self.responder = responder
        self.delay = delay
        self.calls: list[GenerationRequest] = []
        self.active = 0
        self.max_active = 0

    async def generate(self, request: GenerationRequest) -> str:
        self.calls.append(request)
        n = len(self.calls)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(self.delay)
            return self.responder(request, n)
        finally:
            self.active -= 1


def cfg(**kw: Any) -> BatchConfig:
    base: dict[str, Any] = {
        "model": "m",
        "prompt_template": "Classify {item}",
        "json_schema": sentiment_schema(),
    }
    return BatchConfig(**(base | kw))


async def test_malformed_json_retry_recovers_with_feedback() -> None:
    replies = iter(["Sure! The sentiment is positive.", '{"sentiment": "positive"}'])
    backend = ScriptedBackend(lambda _r, _n: next(replies))
    result = await BatchRunner(backend, cfg(max_retries=2), 1).run_item(0, "great")
    assert result.status == "retried_ok"
    assert result.attempts == 2
    assert result.errors[0].startswith("invalid_json")
    assert "Your previous reply was rejected (invalid_json" in backend.calls[1].prompt


async def test_schema_mismatch_retry_recovers() -> None:
    replies = iter(['{"sentiment": "POSITIVE"}', '{"sentiment": "positive"}'])
    result = await BatchRunner(ScriptedBackend(lambda _r, _n: next(replies)), cfg(), 1).run_item(
        0, "x"
    )
    assert (result.status, result.attempts) == ("retried_ok", 2)
    assert result.errors[0].startswith("schema_mismatch at sentiment")


async def test_think_blocks_and_code_fences_are_stripped() -> None:
    raw = '<think>hmm, positive</think>\n```json\n{"sentiment": "positive"}\n```'
    result = await BatchRunner(ScriptedBackend(lambda _r, _n: raw), cfg(), 1).run_item(0, "x")
    assert result.status == "ok"
    assert result.output == {"sentiment": "positive"}


async def test_backend_error_counts_as_attempt_then_recovers() -> None:
    from mcp_suite.servers.local_batch.backends import BackendError

    def responder(_r: GenerationRequest, n: int) -> str:
        if n == 1:
            raise BackendError("ollama HTTP 500: model is loading")
        return '{"sentiment": "neutral"}'

    result = await BatchRunner(ScriptedBackend(responder), cfg(), 1).run_item(0, "x")
    assert (result.status, result.attempts) == ("retried_ok", 2)
    assert result.errors == ["backend_error: ollama HTTP 500: model is loading"]


async def test_semaphore_enforces_exact_concurrency(tmp_path: Path) -> None:
    backend = ScriptedBackend(lambda _r, _n: '{"sentiment": "neutral"}', delay=0.05)
    summary = await run_batch_streaming(
        items=list(range(12)), config=cfg(), backend=backend, concurrency=3, output_dir=tmp_path
    )
    assert backend.max_active == 3
    assert summary["peak_in_flight"] == 3
    assert summary["counts"]["ok"] == 12
    assert len(lines(summary["output_path"])) == 12


async def test_fallbacks_and_artifact_contents(tmp_path: Path) -> None:
    schema = {
        "type": "object",
        "properties": {
            "sentiment": {"enum": ["positive", "negative"]},
            "score": {"type": "number"},
        },
        "required": ["sentiment", "score"],
    }
    backend = ScriptedBackend(lambda _r, _n: '{"sentiment": "positive", "score": "high"}')
    summary = await run_batch_streaming(
        items=["a"],
        config=cfg(json_schema=schema, fallback_mode="null_fill", max_retries=1),
        backend=backend,
        concurrency=1,
        output_dir=tmp_path,
    )
    row = lines(summary["output_path"])[0]
    assert row == {
        "index": 0,
        "status": "null_filled",
        "output": {"sentiment": "positive", "score": None},
        "attempts": 2,
        "errors": [row["errors"][0], row["errors"][1]],
        "latency_ms": row["latency_ms"],
        "input": "a",
        "raw_last": '{"sentiment": "positive", "score": "high"}',
    }
    assert summary["anomalies"] == [
        {"index": 0, "status": "null_filled", "attempts": 2, "last_error": row["errors"][1]}
    ]
    paged = read_jsonl(Path(summary["output_path"]), status="null_filled")
    assert paged["matched"] == 1


async def test_template_errors_skip_inference() -> None:
    backend = ScriptedBackend(lambda _r, _n: "{}")
    result = await BatchRunner(backend, cfg(prompt_template="Classify {text}"), 1).run_item(
        0, {"body": "x"}
    )
    assert result.status == "anomaly"
    assert result.errors == ["template_error: missing field 'text'"]
    assert backend.calls == []


def test_render_prompt_leaves_literal_json_braces_alone() -> None:
    template = 'Item: {title} ({item}). Reply like {"sentiment": "positive"}'
    rendered = render_prompt(template, {"title": "Mug", "n": 2})
    assert rendered == 'Item: Mug ({"title": "Mug", "n": 2}). Reply like {"sentiment": "positive"}'


def test_invalid_inputs_are_rejected() -> None:
    with pytest.raises(BatchInputError, match="not a valid JSON Schema"):
        BatchRunner(ScriptedBackend(lambda _r, _n: ""), cfg(json_schema={"type": "nonsense"}), 1)
    with pytest.raises(BatchInputError, match="max_retries"):
        BatchRunner(ScriptedBackend(lambda _r, _n: ""), cfg(max_retries=-1), 1)


def test_null_fill_without_object_schema_returns_none() -> None:
    assert null_fill({"type": "string"}, "x") is None
    assert null_fill({"properties": {"a": {"type": "integer"}}}, "not a dict") == {"a": None}
