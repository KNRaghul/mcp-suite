"""Example: a local model records sensitive findings, a cloud model reads them redacted,
then the local model picks the task back up with everything re-hydrated.

    python examples/privacy_handoff_client.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

import anyio
from mcp import ClientSession, StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parent.parent


def params(mode: str, db: Path) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "mcp_suite.servers.privacy_handoff", "--mode", mode, "--db", str(db)],
        cwd=str(ROOT),
    )


async def main() -> None:
    db = Path(tempfile.mkdtemp()) / "handoff.db"

    async with stdio_client(params("local", db)) as (r, w), ClientSession(r, w) as local:
        await local.initialize()
        await local.call_tool(
            "create_or_update_task", {"task_id": "inc-7", "goal": "Fix checkout 502s"}
        )
        for section, value, tier, label in [
            ("verified_facts", "pg-main-3.prod.internal", "local_only", "primary DB host"),
            (
                "verified_facts",
                "Connection pool exhausted on pg-main-3.prod.internal",
                "public",
                None,
            ),
            ("rejected_hypotheses", "CDN misconfiguration", "public", None),
            ("git_diff_refs", "9f2e1ab raise pool to 80", "public", None),
        ]:
            await local.call_tool(
                "add_task_fact",
                {
                    "task_id": "inc-7",
                    "section": section,
                    "value": value,
                    "tier": tier,
                    "label": label,
                },
            )

    async with stdio_client(params("cloud", db)) as (r, w), ClientSession(r, w) as cloud:
        await cloud.initialize()
        state = await cloud.call_tool("get_handoff_state", {"task_id": "inc-7"})
        print("CLOUD VIEW:\n", json.dumps(state.structured_content, indent=2))
        await cloud.call_tool(
            "add_task_fact",
            {
                "task_id": "inc-7",
                "section": "next_steps",
                "value": "Add pgbouncer in front of [HOST_1]",
            },
        )

    async with stdio_client(params("local", db)) as (r, w), ClientSession(r, w) as local:
        await local.initialize()
        state = await local.call_tool("get_handoff_state", {"task_id": "inc-7"})
        print("\nLOCAL VIEW:\n", json.dumps(state.structured_content, indent=2))


if __name__ == "__main__":
    anyio.run(main)
