"""A small but real stdio MCP server used as the auto-healer's upstream in tests and demos.

Run directly:  python examples/dummy_upstream_server.py
It exposes tools with strict schemas (ints, bools, floats, arrays, enums), two tools that
fail verbosely, a tool that kills the process (restart tests), a tool that adds a tool at
runtime and announces it (list_changed tests), one resource and one prompt.
"""

from __future__ import annotations

import json
import os
import threading
import traceback
from typing import Literal

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ValidationError

mcp = MCPServer("dummy-upstream", version="1.0.0")


@mcp.tool()
def search(
    query: str,
    limit: int = 10,
    include_archived: bool = False,
    min_score: float = 0.5,
    tags: list[str] | None = None,
) -> str:
    """Search tickets. Echoes the exact (typed) arguments it received as JSON."""
    received = {
        "query": query,
        "limit": limit,
        "include_archived": include_archived,
        "min_score": min_score,
        "tags": tags,
    }
    types_seen = {k: type(v).__name__ for k, v in received.items()}
    return json.dumps({"received": received, "types": types_seen}, sort_keys=True)


@mcp.tool()
def read_file(path: str, max_lines: int = 50) -> str:
    """Pretend to read a file; returns which path and how many lines were requested."""
    return json.dumps({"path": path, "max_lines": max_lines})


@mcp.tool()
def set_status(ticket_id: int, status: Literal["open", "closed", "in_progress"]) -> str:
    """Set a ticket's status."""
    return json.dumps({"ticket_id": ticket_id, "status": status})


class _Priority(BaseModel):
    ticket_id: int
    priority: Literal["low", "medium", "high"]


@mcp.tool()
def set_priority(ticket_id: int, priority: str) -> str:
    """Set ticket priority (low, medium or high). Validated inside the tool, like many servers do."""
    try:
        model = _Priority(ticket_id=ticket_id, priority=priority)  # type: ignore[arg-type]
    except ValidationError as exc:
        raise ToolError(str(exc)) from exc
    return json.dumps(model.model_dump())


def _load_config(name: str) -> dict[str, str]:
    raise KeyError(f"config section {name!r} not found in /etc/app/settings.toml")


def _connect(name: str) -> None:
    try:
        _load_config(name)
    except KeyError as exc:
        raise ConnectionError(f"could not connect to database {name!r}: missing config") from exc


@mcp.tool()
def connect_db(name: str) -> str:
    """Connect to a named database. Always fails with a long chained traceback."""
    try:
        _connect(name)
    except ConnectionError:
        raise ToolError(traceback.format_exc()) from None
    return "connected"


@mcp.tool()
def noisy_echo(text: str) -> str:
    """Echo text. Deliberately print()s to stdout to prove the SDK keeps the wire clean."""
    print(f"stray print from a tool handler: {text}")
    return text


@mcp.tool()
def crash_server(exit_code: int = 3, delay_s: float = 0.0) -> str:
    """Kill this server process (restart tests). delay_s > 0 replies first, then exits."""
    if delay_s <= 0:
        os._exit(exit_code)
    threading.Timer(delay_s, os._exit, args=(exit_code,)).start()
    return f"exiting in {delay_s}s"


@mcp.tool()
def echo_meta(ctx: Context) -> str:
    """Return the `_meta` this call arrived with (trace-propagation tests)."""
    return json.dumps(dict(ctx.request_context.meta or {}), sort_keys=True, default=str)


@mcp.tool()
async def add_dynamic_tool(name: str, ctx: Context) -> str:
    """Register a new echo tool called `name` and send notifications/tools/list_changed."""

    def dynamic(text: str) -> str:
        return f"{name}: {text}"

    mcp.add_tool(dynamic, name=name, description=f"Dynamically added echo tool {name!r}.")
    await ctx.request_context.session.send_tool_list_changed()
    return f"added {name}"


@mcp.resource("dummy://readme", name="readme", mime_type="text/plain")
def readme() -> str:
    """A static resource, so resource pass-through can be tested."""
    return "dummy upstream readme"


@mcp.prompt()
def triage(ticket_id: str) -> str:
    """A prompt template, so prompt pass-through can be tested."""
    return f"Triage ticket {ticket_id}: summarise, assign a priority, propose a next step."


if __name__ == "__main__":
    import argparse

    from mcp_suite.shared.transport import add_transport_args, serve

    parser = argparse.ArgumentParser(description="Dummy upstream MCP server")
    add_transport_args(parser, default_port=8100)
    serve(mcp, parser.parse_args())
