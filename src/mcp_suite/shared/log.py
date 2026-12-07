"""Stderr-only logging for MCP servers.

stdout is the JSON-RPC wire under the stdio transport, so every log record in this
repository is routed to stderr. Call `configure_logging` once, before the server starts.

Trace correlation: `TraceLogMiddleware` (installed by `shared.transport.serve`) copies the
W3C `traceparent` / `tracestate` / `baggage` keys from each request's `_meta` into a
context variable, and every log line written while that request runs ends with
`trace_id=<32 hex> span_id=<16 hex>`. Each traced request also logs one INFO line
(`tools/call <name>`), so a trace id can be followed through every hop. `current_trace()` returns the raw keys so a proxy
can forward them.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from contextvars import ContextVar
from typing import Any

from mcp.server.context import CallNext, HandlerResult, ServerRequestContext

_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s%(trace)s"

TRACE_KEYS = ("traceparent", "tracestate", "baggage")
_TRACEPARENT = re.compile(r"^[0-9a-f]{2}-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$")
_log = logging.getLogger("mcp_suite.trace")
_trace: ContextVar[dict[str, str]] = ContextVar("mcp_suite_trace", default={})  # noqa: B039


def trace_fields(meta: Any) -> dict[str, str]:
    """The W3C trace-context keys present (as strings) in a `_meta` mapping."""
    if not isinstance(meta, dict):
        return {}
    return {k: v for k in TRACE_KEYS if isinstance(v := meta.get(k), str) and v}


def current_trace() -> dict[str, str]:
    """Trace-context keys of the request being handled (empty outside a request)."""
    return dict(_trace.get())


class TraceLogMiddleware:
    """Server middleware: expose the request's trace context to logging while it runs."""

    async def __call__(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        fields = trace_fields(ctx.meta)
        if not fields:
            return await call_next(ctx)
        token = _trace.set(fields)
        try:
            name = ctx.params.get("name") if ctx.params else None
            _log.info("%s%s", ctx.method, f" {name}" if isinstance(name, str) else "")
            return await call_next(ctx)
        finally:
            _trace.reset(token)


class _TraceFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        match = _TRACEPARENT.match(_trace.get().get("traceparent", ""))
        record.trace = f" trace_id={match[1]} span_id={match[2]}" if match else ""
        return True


def configure_logging(level: str | None = None) -> None:
    """Route the root logger (and therefore uvicorn, httpx and mcp) to stderr only.

    Args:
        level: Log level name. Falls back to $MCP_LOG_LEVEL, then INFO.
    """
    resolved = (level or os.environ.get("MCP_LOG_LEVEL") or "INFO").upper()
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter(_FORMAT))
    handler.addFilter(_TraceFilter())
    root.addHandler(handler)
    root.setLevel(resolved)
    # httpx logs every request at INFO; keep it quiet unless debugging.
    logging.getLogger("httpx").setLevel(max(logging.WARNING, root.level))
    logging.captureWarnings(True)


def get_logger(name: str) -> logging.Logger:
    """Return a namespaced logger (handlers come from `configure_logging`)."""
    return logging.getLogger(name)
