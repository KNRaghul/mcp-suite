"""Uniform CLI flags and runner for stdio / streamable-http transports.

Both the low-level `mcp.server.Server` and `MCPServer` (FastMCP's v2 successor) expose
`streamable_http_app(host=...)`, so HTTP is served the same way for all three servers.
Stdio purity guard: before serving, the JSON-RPC wire is moved to a private duplicate of
fd 1, and fd 1 plus `sys.stdout` are pointed at stderr *for the rest of the process*.
A stray `print()` or C-level write from any dependency therefore lands on stderr.

Why not rely on the SDK alone: mcp 2.x's `stdio_server()` also diverts fd 1, but restores
it on exit. Text printed while serving sits in Python's block buffer (stdout is a pipe)
and is flushed onto the restored wire at interpreter shutdown, a stray non-JSON-RPC line
observed in testing. Never restoring fd 1 removes that window entirely.

HTTP auth: `--auth-token` / `$MCP_AUTH_TOKEN` puts every HTTP request behind
`Authorization: Bearer <token>` (constant-time compare). Binding a non-loopback host without
a token logs a warning; servers that expose unredacted data refuse it (see `is_loopback`).
"""

from __future__ import annotations

import argparse
import hmac
import io
import ipaddress
import json
import os
import sys
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

import anyio
from mcp.server import Server
from mcp.server.caching import CacheableMethod, CacheHint
from mcp.server.mcpserver import MCPServer
from mcp.server.stdio import stdio_server

from mcp_suite.shared.log import TraceLogMiddleware, configure_logging, get_logger

log = get_logger("mcp_suite.shared.transport")

# 2026-07-28 caching hints for servers whose tool/prompt/resource lists never change while
# the process runs. "private": a cached list is reused only within one authorization context.
STATIC_LIST_CACHE_HINTS: dict[CacheableMethod, CacheHint] = {
    method: CacheHint(ttl_ms=300_000, scope="private")
    for method in ("tools/list", "prompts/list", "resources/list", "resources/templates/list")
}


def add_transport_args(parser: argparse.ArgumentParser, default_port: int) -> None:
    """Add --transport/--host/--port/--log-level to a server's argument parser."""
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="stdio",
        help="stdio (default; Claude Desktop/Code subprocess) or streamable-http.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind host.")
    parser.add_argument("--port", type=int, default=default_port, help="HTTP bind port.")
    parser.add_argument("--log-level", default=None, help="DEBUG/INFO/WARNING (stderr only).")
    parser.add_argument(
        "--auth-token",
        default=os.environ.get("MCP_AUTH_TOKEN"),
        help="HTTP only: require 'Authorization: Bearer <token>' (env MCP_AUTH_TOKEN).",
    )


def is_loopback(host: str) -> bool:
    """True for localhost / 127.0.0.0/8 / ::1, the only binds that are safe without auth."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


class BearerAuth:
    """Minimal ASGI middleware: reject HTTP requests without the expected bearer token."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = dict(scope.get("headers") or [])
            supplied = headers.get(b"authorization", b"")
            if not hmac.compare_digest(supplied, self.expected):
                body = json.dumps({"error": "unauthorized"}).encode()
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"www-authenticate", b"Bearer"),
                            (b"content-length", str(len(body)).encode()),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


def claim_stdout_for_protocol() -> anyio.AsyncFile[str]:
    """Move the JSON-RPC wire off fd 1 and send everything else written to stdout to stderr."""
    sys.stdout.flush()
    wire_fd = os.dup(1)
    os.dup2(2, 1)  # C-level writes and inherited child fds now hit stderr
    sys.stdout = sys.stderr  # Python-level print() goes to stderr, unbuffered by line
    wire = io.TextIOWrapper(os.fdopen(wire_fd, "wb"), encoding="utf-8", newline="\n")
    return anyio.wrap_file(wire)


async def _serve_stdio(server: Server[Any]) -> None:
    stdout = claim_stdout_for_protocol()
    async with stdio_server(stdout=stdout) as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def serve(server: Server[Any] | MCPServer[Any], args: argparse.Namespace) -> None:
    """Run `server` on the transport selected by `args` (blocking)."""
    configure_logging(args.log_level)
    server.middleware.append(TraceLogMiddleware())
    if args.transport == "stdio":
        log.info("serving %s over stdio", server.name)
        # MCPServer wraps a low-level Server; run that directly so the guarded wire is used.
        lowlevel = server._lowlevel_server if isinstance(server, MCPServer) else server
        anyio.run(_serve_stdio, lowlevel)
        return

    import uvicorn

    app: Any = server.streamable_http_app(host=args.host)
    token = getattr(args, "auth_token", None)
    if token:
        app = BearerAuth(app, token)
    elif not is_loopback(args.host):
        log.warning(
            "serving on non-loopback host %s WITHOUT auth; set --auth-token / MCP_AUTH_TOKEN",
            args.host,
        )
    log.info(
        "serving %s over streamable-http at http://%s:%d/mcp (auth: %s)",
        server.name,
        args.host,
        args.port,
        "bearer" if token else "none",
    )
    # log_config=None: uvicorn's default config sends access logs to stdout.
    uvicorn.run(app, host=args.host, port=args.port, log_config=None)
