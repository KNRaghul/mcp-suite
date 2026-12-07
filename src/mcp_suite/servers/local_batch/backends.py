"""Inference backends: Ollama native API and any OpenAI-compatible server (vLLM, Ollama /v1)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Protocol

import httpx

FormatMode = Literal["schema", "json", "none"]


class BackendError(RuntimeError):
    """The inference server failed or returned an unusable response."""


@dataclass(frozen=True)
class GenerationRequest:
    model: str
    prompt: str
    json_schema: dict[str, Any]
    format_mode: FormatMode
    temperature: float
    max_tokens: int


class Backend(Protocol):
    name: str
    base_url: str

    async def generate(self, request: GenerationRequest) -> str:
        """Return the raw text completion for one prompt."""
        ...


class OllamaBackend:
    """POST /api/generate with `format` = JSON schema (structured outputs), "json", or unset."""

    name = "ollama"

    def __init__(
        self,
        client: httpx.AsyncClient,
        base_url: str = "http://127.0.0.1:11434",
        keep_alive: str = "5m",
        think: bool | None = False,
    ) -> None:
        self.client = client
        self.base_url = base_url.rstrip("/")
        self.keep_alive = keep_alive
        self.think = think

    async def generate(self, request: GenerationRequest) -> str:
        body: dict[str, Any] = {
            "model": request.model,
            "prompt": request.prompt,
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": {"temperature": request.temperature, "num_predict": request.max_tokens},
        }
        if self.think is not None:
            body["think"] = self.think
        if request.format_mode == "schema":
            body["format"] = request.json_schema
        elif request.format_mode == "json":
            body["format"] = "json"
        try:
            resp = await self.client.post(f"{self.base_url}/api/generate", json=body)
        except httpx.HTTPError as exc:
            raise BackendError(f"ollama request failed: {type(exc).__name__}: {exc}") from exc
        if resp.status_code != 200:
            raise BackendError(f"ollama HTTP {resp.status_code}: {resp.text[:300]}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise BackendError(f"ollama returned non-JSON body: {resp.text[:200]}") from exc
        if "error" in data:
            raise BackendError(f"ollama error: {data['error']}")
        response = str(data.get("response") or "")
        if not response.strip() and data.get("thinking"):
            # Observed on Ollama 0.13.5 + qwen3-vl: `think: false` is ignored and the constrained
            # output lands in `thinking` with an empty `response`. Validation still applies.
            return str(data["thinking"])
        return response


class OpenAICompatBackend:
    """POST /v1/chat/completions with `response_format` (vLLM, LM Studio, Ollama's /v1, ...)."""

    name = "openai"

    def __init__(
        self, client: httpx.AsyncClient, base_url: str, api_key: str | None = None
    ) -> None:
        self.client = client
        self.base_url = base_url.rstrip("/").removesuffix("/v1")
        self.api_key = api_key

    async def generate(self, request: GenerationRequest) -> str:
        body: dict[str, Any] = {
            "model": request.model,
            "messages": [{"role": "user", "content": request.prompt}],
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
        }
        if request.format_mode == "schema":
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "item", "schema": request.json_schema},
            }
        elif request.format_mode == "json":
            body["response_format"] = {"type": "json_object"}
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        try:
            resp = await self.client.post(
                f"{self.base_url}/v1/chat/completions", json=body, headers=headers
            )
        except httpx.HTTPError as exc:
            raise BackendError(
                f"openai-compatible request failed: {type(exc).__name__}: {exc}"
            ) from exc
        if resp.status_code != 200:
            raise BackendError(f"openai-compatible HTTP {resp.status_code}: {resp.text[:300]}")
        try:
            content = resp.json()["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise BackendError(f"unexpected completion payload: {resp.text[:200]}") from exc
        return str(content or "")
