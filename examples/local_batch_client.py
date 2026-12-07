"""Example: probe local capacity, then run a schema-verified batch on Ollama.

python examples/local_batch_client.py [model]      # default model: qwen3:4b
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

import anyio
from mcp import ClientSession, StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parent.parent
MODEL = sys.argv[1] if len(sys.argv) > 1 else "qwen3:4b"

SCHEMA = {
    "type": "object",
    "properties": {
        "sentiment": {"type": "string", "enum": ["positive", "negative", "neutral"]},
        "topic": {"type": "string"},
    },
    "required": ["sentiment", "topic"],
}


async def main() -> None:
    out_dir = Path(tempfile.mkdtemp())
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mcp_suite.servers.local_batch", "--output-dir", str(out_dir)],
        cwd=str(ROOT),
    )
    async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
        await session.initialize()
        cap = await session.call_tool("get_local_capacity", {"model": MODEL})
        c = cap.structured_content or {}
        print(f"accelerator={c.get('accelerator')} safe_concurrency={c.get('safe_concurrency')}")
        for line in c.get("reasoning", []):
            print("  -", line)

        result = await session.call_tool(
            "run_verified_batch",
            {
                "items": [
                    {"review": "Shipping took three weeks and the box was crushed."},
                    {"review": "The battery easily lasts two days. Love it."},
                    {"review": "It is a phone. It makes calls."},
                ],
                "prompt_template": "Extract sentiment and main topic from this review: {review}",
                "json_schema": SCHEMA,
                "model": MODEL,
                "fallback_mode": "null_fill",
                "max_tokens": 96,
            },
        )
        if result.is_error:
            print("batch failed:", result.content)
            return
        summary = result.structured_content or {}
        print("\nsummary:", json.dumps(summary, indent=2))
        rows = await session.call_tool(
            "read_batch_results", {"batch_id": summary["batch_id"], "limit": 3}
        )
        for row in (rows.structured_content or {}).get("rows", []):
            print(row["index"], row["status"], row["output"])


if __name__ == "__main__":
    anyio.run(main)
