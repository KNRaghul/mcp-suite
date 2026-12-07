"""The auto-healer MCP proxy.

Downstream client (Claude / Ollama agent)  <-->  this proxy  <-->  upstream stdio MCP server

On every ``tools/call`` the proxy:
1. routes the tool name (fuzzy-matching a misspelled tool name onto a real one),
2. heals the arguments against the upstream tool's ``inputSchema`` (see `repair.py`),
3. validates the healed arguments with jsonschema and, if they are still invalid,
   answers immediately with a one-line hint instead of spending an upstream round trip,
4. forwards the call, compressing any verbose upstream error into a one-line hint
   (restarting the upstream if it has died; see `upstream.py`),
5. records the outcome (clean_pass / healed_pass / failed) in SQLite telemetry.

Upstream resources and prompts are passed through unchanged, and upstream
``list_changed`` notifications mark the cached lists stale and are forwarded downstream.

It is built on the low-level ``mcp.server.Server`` because the tool list is dynamic
(discovered from the upstream at runtime) rather than declared with decorators.
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import anyio
import mcp_types as types
from jsonschema import SchemaError
from jsonschema.exceptions import best_match
from jsonschema.protocols import Validator
from jsonschema.validators import validator_for
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment
from mcp.server import Server, ServerRequestContext
from mcp.server.session import ServerSession
from mcp.shared.exceptions import MCPError

from mcp_suite import __version__
from mcp_suite.servers.auto_healer.errors import compress_error, hint_from_validation_error
from mcp_suite.servers.auto_healer.repair import Repair, heal_arguments, match_name
from mcp_suite.servers.auto_healer.telemetry import CallStatus, TelemetryStore
from mcp_suite.servers.auto_healer.upstream import ListChangedKind, Upstream, UpstreamUnavailable
from mcp_suite.shared.log import get_logger, trace_fields

log = get_logger("auto_healer")

TELEMETRY_TOOL_NAME = "get_healer_telemetry"
TELEMETRY_TOOL = types.Tool(
    name=TELEMETRY_TOOL_NAME,
    description=(
        "Auto-healer stats: counts of clean_pass/healed_pass/failed calls, heal and failure "
        "rates, most common repair kinds, per-model breakdown and the most recent calls."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "limit": {
                "type": "integer",
                "minimum": 0,
                "maximum": 500,
                "default": 20,
                "description": "How many recent calls to include.",
            },
            "tool": {"type": "string", "description": "Only count calls to this tool."},
            "since_hours": {"type": "number", "description": "Only count calls in this window."},
        },
        "additionalProperties": False,
    },
)


@dataclass
class HealerConfig:
    """Runtime configuration for the proxy."""

    upstream_command: str
    upstream_args: list[str] = field(default_factory=list)
    upstream_env: dict[str, str] = field(default_factory=dict)
    upstream_cwd: str | None = None
    db_path: Path = Path("auto_healer.db")
    model_id: str | None = None
    fuzzy_cutoff: float = 0.75
    local_validation: bool = True  # False: skip jsonschema pre-validation, let upstream decide
    telemetry_days: float | None = None  # prune telemetry rows older than this (None = keep all)
    restart_timeout_s: float = 30.0
    max_restarts: int = 5  # circuit breaker: restarts allowed per window (<= 0 disables)
    restart_window_s: float = 60.0


@dataclass
class ProxyState:
    """Per-connection state: the supervised upstream and its discovered tools."""

    upstream: Upstream
    telemetry: TelemetryStore
    config: HealerConfig
    tools: dict[str, types.Tool] = field(default_factory=dict)
    tools_stale: bool = True
    downstream: ServerSession | None = None  # last client session, for list_changed forwarding
    records_since_prune: int = 0
    _validators: dict[str, tuple[str, Validator | None]] = field(default_factory=dict)

    @property
    def session(self) -> ClientSession:
        """The live upstream session (raises UpstreamUnavailable if it is down)."""
        return self.upstream.require_session()

    async def live_session(self) -> tuple[ClientSession, bool]:
        """Session to send on, restarting a dead upstream first. Returns (session, restarted)."""
        if not self.upstream.dead:
            return self.session, False
        session = await self.upstream.restart()
        self.tools_stale = True
        return session, True

    def maybe_prune(self) -> None:
        """Apply telemetry retention at startup and then every 500 recorded calls."""
        if self.config.telemetry_days is None:
            return
        if self.records_since_prune == 0 or self.records_since_prune >= 500:
            removed = self.telemetry.prune(self.config.telemetry_days)
            if removed:
                log.info(
                    "pruned %d telemetry rows older than %s days",
                    removed,
                    self.config.telemetry_days,
                )
            self.records_since_prune = 0
        self.records_since_prune += 1

    async def refresh_tools(self) -> None:
        """Re-read the upstream tool list (following pagination)."""
        tools: dict[str, types.Tool] = {}
        cursor: str | None = None
        while True:
            page_params = types.PaginatedRequestParams(cursor=cursor) if cursor else None
            page = await (await self.live_session())[0].list_tools(params=page_params)
            tools.update({t.name: t for t in page.tools})
            cursor = page.next_cursor
            if not cursor:
                break
        if TELEMETRY_TOOL_NAME in tools:
            log.warning("upstream tool %r is shadowed by the proxy's own tool", TELEMETRY_TOOL_NAME)
            tools.pop(TELEMETRY_TOOL_NAME)
        self.tools = tools
        self.tools_stale = False

    def validator(self, tool: types.Tool) -> Validator | None:
        """Compiled (and cached) jsonschema validator for a tool, None if its schema is invalid."""
        key = json.dumps(tool.input_schema, sort_keys=True)
        cached = self._validators.get(tool.name)
        if cached and cached[0] == key:
            return cached[1]
        cls = validator_for(tool.input_schema)
        compiled: Validator | None
        try:
            cls.check_schema(tool.input_schema)
            compiled = cls(tool.input_schema)
        except SchemaError as exc:
            log.warning(
                "tool %r has an invalid inputSchema, skipping validation: %s", tool.name, exc
            )
            compiled = None
        self._validators[tool.name] = (key, compiled)
        return compiled


def _error_result(hint: str, repairs: list[Repair]) -> types.CallToolResult:
    meta = {"auto_healer": {"repairs": [r.as_dict() for r in repairs]}} if repairs else None
    return types.CallToolResult(content=[types.TextContent(text=hint)], is_error=True, _meta=meta)


def _client_name(ctx: ServerRequestContext[Any], params: types.CallToolRequestParams) -> str | None:
    meta = params.meta or {}
    info = meta.get(types.CLIENT_INFO_META_KEY)
    if isinstance(info, dict) and isinstance(info.get("name"), str):
        return str(info["name"])
    client_params = ctx.session.client_params
    if client_params is not None:
        return client_params.client_info.name
    return None


def _result_text(result: types.CallToolResult) -> str:
    return "\n".join(c.text for c in result.content if isinstance(c, types.TextContent))


def build_server(config: HealerConfig) -> Server[ProxyState]:
    """Create the proxy server. The upstream process is started in the server lifespan."""

    @asynccontextmanager
    async def lifespan(_: Server[ProxyState]) -> AsyncIterator[ProxyState]:
        params = StdioServerParameters(
            command=config.upstream_command,
            args=config.upstream_args,
            env={**get_default_environment(), **config.upstream_env},
            cwd=config.upstream_cwd,
        )
        telemetry = TelemetryStore(config.db_path)
        client_info = types.Implementation(name="mcp-auto-healer", version=__version__)
        holder: dict[str, ProxyState] = {}

        async def on_list_changed(kind: ListChangedKind) -> None:
            state = holder.get("state")
            if state is None:
                return
            if kind == "tools":
                state.tools_stale = True
            log.info("upstream %s list changed", kind)
            if state.downstream is not None:
                send = {
                    "tools": state.downstream.send_tool_list_changed,
                    "resources": state.downstream.send_resource_list_changed,
                    "prompts": state.downstream.send_prompt_list_changed,
                }[kind]
                try:
                    await send()
                except Exception as exc:  # the client may be gone; never break the proxy
                    log.debug("could not forward %s list_changed: %s", kind, exc)

        upstream = Upstream(
            params,
            client_info,
            on_list_changed,
            config.restart_timeout_s,
            max_restarts=config.max_restarts,
            restart_window_s=config.restart_window_s,
        )
        try:
            async with anyio.create_task_group() as tg:
                try:
                    await tg.start(upstream.run)
                except Exception:
                    log.error(
                        "could not start upstream MCP server %r; check the command and its stderr",
                        [config.upstream_command, *config.upstream_args],
                    )
                    raise
                state = ProxyState(upstream=upstream, telemetry=telemetry, config=config)
                holder["state"] = state
                state.maybe_prune()
                await state.refresh_tools()
                assert upstream.init is not None
                log.info(
                    "connected to upstream %r with %d tools; telemetry at %s",
                    upstream.init.server_info.name,
                    len(state.tools),
                    config.db_path,
                )
                yield state
                tg.cancel_scope.cancel()
        finally:
            telemetry.store.close()

    def upstream_supports(state: ProxyState, capability: str) -> bool:
        init = state.upstream.init
        return init is not None and getattr(init.capabilities, capability, None) is not None

    async def on_list_tools(
        ctx: ServerRequestContext[ProxyState], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        state = ctx.lifespan_context
        state.downstream = ctx.session
        await state.refresh_tools()
        return types.ListToolsResult(tools=[*state.tools.values(), TELEMETRY_TOOL])

    # ---- resources and prompts: transparent pass-through (empty if the upstream has none)
    async def on_list_resources(
        ctx: ServerRequestContext[ProxyState], params: types.PaginatedRequestParams | None
    ) -> types.ListResourcesResult:
        state = ctx.lifespan_context
        state.downstream = ctx.session
        if not upstream_supports(state, "resources"):
            return types.ListResourcesResult(resources=[])
        session, _ = await state.live_session()
        return await session.list_resources(params=params)

    async def on_list_resource_templates(
        ctx: ServerRequestContext[ProxyState], params: types.PaginatedRequestParams | None
    ) -> types.ListResourceTemplatesResult:
        state = ctx.lifespan_context
        if not upstream_supports(state, "resources"):
            return types.ListResourceTemplatesResult(resource_templates=[])
        session, _ = await state.live_session()
        return await session.list_resource_templates(params=params)

    async def on_read_resource(
        ctx: ServerRequestContext[ProxyState], params: types.ReadResourceRequestParams
    ) -> types.ReadResourceResult:
        state = ctx.lifespan_context
        session, _ = await state.live_session()
        return await session.read_resource(str(params.uri))

    async def on_list_prompts(
        ctx: ServerRequestContext[ProxyState], params: types.PaginatedRequestParams | None
    ) -> types.ListPromptsResult:
        state = ctx.lifespan_context
        state.downstream = ctx.session
        if not upstream_supports(state, "prompts"):
            return types.ListPromptsResult(prompts=[])
        session, _ = await state.live_session()
        return await session.list_prompts(params=params)

    async def on_get_prompt(
        ctx: ServerRequestContext[ProxyState], params: types.GetPromptRequestParams
    ) -> types.GetPromptResult:
        state = ctx.lifespan_context
        session, _ = await state.live_session()
        return await session.get_prompt(params.name, params.arguments)

    async def on_call_tool(
        ctx: ServerRequestContext[ProxyState], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        state = ctx.lifespan_context
        state.downstream = ctx.session
        started = time.perf_counter()
        meta = params.meta or {}
        model_id = meta.get("model_id") or config.model_id or _client_name(ctx, params)
        client = _client_name(ctx, params)
        repairs: list[Repair] = []

        def record(
            tool: str,
            status: CallStatus,
            stage: str | None = None,
            hint: str | None = None,
            raw_chars: int | None = None,
        ) -> None:
            state.maybe_prune()
            state.telemetry.record(
                tool=tool,
                status=status,
                repairs=[r.as_dict() for r in repairs],
                model_id=str(model_id) if model_id else None,
                client=client,
                latency_ms=(time.perf_counter() - started) * 1000,
                stage=stage,
                error_hint=hint,
                raw_error_chars=raw_chars,
            )

        if params.name == TELEMETRY_TOOL_NAME:
            healed = heal_arguments(params.arguments, TELEMETRY_TOOL.input_schema)
            args = healed.arguments
            summary = state.telemetry.summary(
                limit=int(args.get("limit", 20)),
                tool=args.get("tool"),
                since_hours=args.get("since_hours"),
            )
            return types.CallToolResult(
                content=[types.TextContent(text=json.dumps(summary, indent=2))],
                structured_content=summary,
            )

        # 1. Route the tool name (re-reading the list if the upstream announced a change).
        if state.tools_stale:
            await state.refresh_tools()
        tool = state.tools.get(params.name)
        if tool is None:
            await state.refresh_tools()
            tool = state.tools.get(params.name)
        if tool is None:
            target = match_name(params.name, list(state.tools), config.fuzzy_cutoff)
            if target is None:
                hint = f"Unknown tool '{params.name}'. Available tools: {sorted(state.tools)}"
                record(params.name, "failed", "routing", hint)
                return _error_result(hint, repairs)
            repairs.append(Repair("tool_rename", params.name, f"{params.name} -> {target}"))
            tool = state.tools[target]

        # 2. Heal arguments.
        healed = heal_arguments(params.arguments, tool.input_schema, config.fuzzy_cutoff)
        repairs.extend(healed.repairs)

        # 3. Validate locally; a precise hint beats an upstream round trip.
        validator = state.validator(tool) if config.local_validation else None
        if validator is not None:
            error = best_match(validator.iter_errors(healed.arguments))
            if error is not None:
                hint = hint_from_validation_error(error, tool.input_schema)
                record(tool.name, "failed", "validation", hint)
                return _error_result(hint, repairs)

        # 4. Forward. A dead upstream is restarted *before* sending (nothing ran yet);
        #    one that dies *during* the call is restarted but the call is not replayed.
        try:
            session, restarted = await state.live_session()
        except UpstreamUnavailable as exc:
            hint = f"Upstream server is down and could not be restarted: {exc}"
            record(tool.name, "failed", "upstream", hint)
            return _error_result(hint, repairs)
        try:
            # Forward only the W3C trace-context keys so the upstream joins the same trace.
            trace = cast(types.RequestParamsMeta, trace_fields(params.meta)) or None
            result = await session.call_tool(tool.name, healed.arguments, meta=trace)
        except MCPError as exc:
            if exc.code != types.CONNECTION_CLOSED and not state.upstream.dead:
                raw = exc.message or type(exc).__name__
                hint = compress_error(raw)
                record(tool.name, "failed", "upstream", hint, len(raw))
                return _error_result(hint, repairs)
            try:
                await state.upstream.restart()
                state.tools_stale = True
                hint = (
                    f"Upstream server crashed while running '{tool.name}' and was restarted; "
                    "the call may have partly run, so retry it only if that is safe."
                )
            except UpstreamUnavailable as restart_exc:
                hint = (
                    f"Upstream server crashed while running '{tool.name}' and could not be "
                    f"restarted: {restart_exc}"
                )
            record(tool.name, "failed", "upstream", hint)
            return _error_result(hint, repairs)
        except Exception as exc:  # upstream protocol errors, timeouts, crashed process
            raw = str(exc) or type(exc).__name__
            hint = compress_error(raw)
            record(tool.name, "failed", "upstream", hint, len(raw))
            return _error_result(hint, repairs)

        if result.is_error:
            raw = _result_text(result)
            hint = compress_error(raw)
            record(tool.name, "failed", "upstream", hint, len(raw))
            return _error_result(hint, repairs)

        # 5. Success.
        record(tool.name, "healed_pass" if repairs else "clean_pass")
        if repairs or restarted:
            merged = dict(result.meta or {})
            info: dict[str, Any] = {"repairs": [r.as_dict() for r in repairs]}
            if restarted:
                info["upstream_restarted"] = True
            merged["auto_healer"] = info
            result = result.model_copy(update={"meta": merged})
        return result

    return Server(
        "auto-healer",
        version=__version__,
        instructions=(
            "Proxy in front of another MCP server. Tool calls are repaired (key typos, "
            "stringified numbers/booleans, enum casing) before forwarding; errors come back "
            "as one-line hints. Call get_healer_telemetry for repair statistics."
        ),
        lifespan=lifespan,
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
        on_list_resources=on_list_resources,
        on_list_resource_templates=on_list_resource_templates,
        on_read_resource=on_read_resource,
        on_list_prompts=on_list_prompts,
        on_get_prompt=on_get_prompt,
    )
