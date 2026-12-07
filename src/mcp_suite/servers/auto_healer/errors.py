"""Compress verbose tool errors into one actionable line.

Small models waste whole turns parsing 40-line tracebacks. These helpers turn
Pydantic validation dumps, Python tracebacks and jsonschema errors into a single
hint such as ``Invalid arg 'status': expected one of ['open', 'closed'], got 'active'``.
"""

from __future__ import annotations

import re
from typing import Any

from jsonschema import ValidationError

MAX_HINT_CHARS = 300

# One Pydantic error block:
#   status
#     Input should be 'open' or 'closed' [type=literal_error, input_value='active', input_type=str]
_PYDANTIC_ERR = re.compile(
    r"^(?P<loc>[^\n\[\]]+)\n[ \t]+(?P<msg>[^\n]*?)[ \t]*"
    r"\[type=(?P<type>[\w.]+)(?:,[ \t]*input_value=(?P<input>.*?))?(?:,[ \t]*input_type=\w+)?\]",
    re.MULTILINE,
)
_PYDANTIC_HEADER = re.compile(r"\d+ validation errors? for \S+")
_TOOL_PREFIX = re.compile(r"^(?:Error executing tool [\w.-]+:\s*)+")
_EXC_LINE = re.compile(r"^(?:[A-Za-z_][\w.]*\.)?[A-Z]\w*(?:Error|Exception|Exit|Interrupt)\b:?.*$")
_QUOTED = re.compile(r"'((?:[^'\\]|\\.)*)'")


def _clip(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= MAX_HINT_CHARS else text[: MAX_HINT_CHARS - 1] + "…"


def _pydantic_hints(text: str) -> list[str]:
    hints: list[str] = []
    for m in _PYDANTIC_ERR.finditer(text):
        loc = m.group("loc").strip()
        if _PYDANTIC_HEADER.search(loc):
            continue
        msg = m.group("msg").strip().rstrip(",")
        err_type = m.group("type")
        got = (m.group("input") or "").strip()
        if err_type == "missing":
            hints.append(f"Missing required arg '{loc}'")
        elif err_type in ("literal_error", "enum"):
            expected = _QUOTED.findall(msg)
            hints.append(f"Invalid arg '{loc}': expected one of {expected!r}, got {got}")
        elif err_type == "extra_forbidden":
            hints.append(f"Unknown arg '{loc}' is not allowed")
        else:
            suffix = f", got {got}" if got else ""
            hints.append(f"Invalid arg '{loc}': {msg}{suffix}")
    return hints


def _traceback_hint(lines: list[str]) -> str | None:
    if not any(line.startswith("Traceback (most recent call last)") for line in lines):
        return None
    for line in reversed(lines):
        stripped = line.strip()
        if stripped and _EXC_LINE.match(stripped):
            return stripped
    return None


def compress_error(text: str) -> str:
    """Return a single-line, actionable summary of a verbose error message."""
    text = _TOOL_PREFIX.sub("", text.strip())
    if not text:
        return "Tool failed without an error message"
    hints = _pydantic_hints(text)
    if hints:
        return _clip("; ".join(hints))
    lines = text.splitlines()
    tb = _traceback_hint(lines)
    if tb is not None:
        nested = _pydantic_hints(tb)
        return _clip("; ".join(nested) if nested else tb)
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith(('File "', "Traceback", "^", "For further")):
            return _clip(stripped)
    return _clip(text)


def _loc(error: ValidationError) -> str:
    parts = [str(p) for p in error.absolute_path]
    return ".".join(parts) if parts else "<root>"


def hint_from_validation_error(error: ValidationError, schema: dict[str, Any]) -> str:
    """Render a jsonschema `ValidationError` as a one-line hint."""
    loc = _loc(error)
    validator = error.validator
    if validator == "enum":
        return _clip(
            f"Invalid arg '{loc}': expected one of {error.validator_value!r}, got {error.instance!r}"
        )
    if validator == "required":
        m = _QUOTED.search(error.message)
        name = m.group(1) if m else error.message
        prefix = "" if loc == "<root>" else f"{loc}."
        return _clip(f"Missing required arg '{prefix}{name}'")
    if validator == "type":
        return _clip(
            f"Invalid arg '{loc}': expected {error.validator_value}, "
            f"got {type(error.instance).__name__} {error.instance!r}"
        )
    if validator == "additionalProperties":
        allowed = sorted((schema.get("properties") or {}).keys())
        return _clip(f"{error.message}; allowed args: {allowed}")
    if validator == "dependentRequired":
        names = _QUOTED.findall(error.message)
        if len(names) == 2:
            return _clip(f"Missing required arg '{names[0]}' (needed when '{names[1]}' is given)")
    if validator == "const":
        return _clip(
            f"Invalid arg '{loc}': expected {error.validator_value!r}, got {error.instance!r}"
        )
    return _clip(f"Invalid arg '{loc}': {error.message}")
