"""CLI: python -m mcp_suite.servers.local_batch [--backend ollama|openai] [--base-url URL] [transport flags]"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from mcp_suite.servers.local_batch.server import BatchServerConfig, build_server
from mcp_suite.shared.db import default_data_dir
from mcp_suite.shared.transport import add_transport_args, serve


def main(argv: list[str] | None = None) -> None:
    """Entry point for `mcp-local-batch`."""
    parser = argparse.ArgumentParser(
        prog="mcp-local-batch",
        description="Hardware-aware local batch inference with JSON Schema verification.",
    )
    add_transport_args(parser, default_port=8103)
    parser.add_argument(
        "--backend",
        choices=["ollama", "openai"],
        default=os.environ.get("LOCAL_BATCH_BACKEND", "ollama"),
        help="ollama (native /api/generate) or openai (OpenAI-compatible, e.g. vLLM).",
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("LOCAL_BATCH_BASE_URL")
        or os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434"),
        help="Inference server URL.",
    )
    parser.add_argument(
        "--probe-url",
        default=os.environ.get("LOCAL_BATCH_PROBE_URL"),
        help="Ollama URL used for /api/ps capacity probing (defaults to --base-url).",
    )
    parser.add_argument("--default-model", default=os.environ.get("LOCAL_BATCH_MODEL"))
    parser.add_argument(
        "--output-dir",
        default=os.environ.get("LOCAL_BATCH_OUTPUT_DIR") or str(default_data_dir() / "batches"),
        help="Where JSONL artifacts are written.",
    )
    parser.add_argument("--max-items", type=int, default=1000)
    parser.add_argument("--request-timeout", type=float, default=300.0, help="Seconds per request.")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    base_url = args.base_url if "://" in args.base_url else f"http://{args.base_url}"
    cfg = BatchServerConfig(
        backend=args.backend,
        base_url=base_url,
        api_key=os.environ.get("LOCAL_BATCH_API_KEY"),
        output_dir=Path(args.output_dir).expanduser(),
        default_model=args.default_model,
        max_items=args.max_items,
        request_timeout_s=args.request_timeout,
        probe_url=args.probe_url,
    )
    serve(build_server(cfg), args)


if __name__ == "__main__":
    main()
