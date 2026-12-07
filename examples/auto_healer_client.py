"""Example: drive the auto-healer proxy (wrapping the dummy upstream) like a sloppy small model.

python examples/auto_healer_client.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

import anyio
import mcp_types as types
from mcp import ClientSession, StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parent.parent


def text(result: types.CallToolResult) -> str:
    return "\n".join(c.text for c in result.content if isinstance(c, types.TextContent))


async def main() -> None:
    db = Path(tempfile.mkdtemp()) / "healer.db"
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "mcp_suite.servers.auto_healer",
            "--db",
            str(db),
            "--model-id",
            "demo-llm",
            "--",
            sys.executable,
            str(ROOT / "examples" / "dummy_upstream_server.py"),
        ],
        cwd=str(ROOT),
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        print("tools:", [t.name for t in (await session.list_tools()).tools])

        sloppy_calls = [
            ("read_file", {"filepath": "/var/log/app.log", "maxLines": "20"}),
            ("search", {"qeury": "timeout", "limit": "5", "include_archived": "yes", "tags": "p1"}),
            ("set_status", {"ticket_id": "42", "status": "CLOSED"}),
            ("set_status", {"ticket_id": 42, "status": "active"}),
            ("set_priority", {"ticket_id": 42, "priority": "urgent"}),
            ("connect_db", {"name": "prod"}),
        ]
        for name, args in sloppy_calls:
            result = await session.call_tool(name, args)
            repairs = (result.meta or {}).get("auto_healer", {}).get("repairs", [])
            status = "ERROR" if result.is_error else "ok"
            print(f"\n{name}({args}) -> {status}: {text(result)}")
            for r in repairs:
                print(f"   repaired {r['kind']}: {r['detail']}")

        stats = await session.call_tool("get_healer_telemetry", {"limit": 0})
        print("\ntelemetry:", json.dumps(stats.structured_content, indent=2))


if __name__ == "__main__":
    anyio.run(main)
