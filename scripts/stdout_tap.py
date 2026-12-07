"""Transparent stdio tap: run a command, forward stdin, tee its stdout to a capture file.

Usage: python scripts/stdout_tap.py <capture_file> <command> [args...]

Used by the live verification to record every byte an MCP server writes to stdout while a
real `mcp.client.stdio.stdio_client` session drives it, so the bytes can be audited afterwards.
"""

from __future__ import annotations

import contextlib
import io
import signal
import subprocess
import sys
import threading
from typing import IO, cast


def main() -> int:
    capture_path, cmd = sys.argv[1], sys.argv[2:]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert proc.stdin is not None and proc.stdout is not None
    child_in: IO[bytes] = proc.stdin
    child_out = cast(io.BufferedReader, proc.stdout)

    def forward_signal(signum: int, _frame: object) -> None:
        proc.send_signal(signum)

    signal.signal(signal.SIGTERM, forward_signal)
    signal.signal(signal.SIGINT, forward_signal)

    def pump_stdin() -> None:
        try:
            while chunk := cast(io.BufferedReader, sys.stdin.buffer).read1(65536):
                child_in.write(chunk)
                child_in.flush()
        except (BrokenPipeError, ValueError, OSError):
            pass
        finally:
            with contextlib.suppress(OSError):
                child_in.close()

    threading.Thread(target=pump_stdin, daemon=True).start()
    with open(capture_path, "wb") as capture:
        while chunk := child_out.read1(65536):
            capture.write(chunk)
            capture.flush()
            try:
                sys.stdout.buffer.write(chunk)
                sys.stdout.buffer.flush()
            except BrokenPipeError:
                break
    return proc.wait()


if __name__ == "__main__":
    sys.exit(main())
