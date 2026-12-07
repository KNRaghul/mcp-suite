"""Best-effort PII redaction of query results, applied before rows leave the server.

Two rules, either one is enough to redact:
* Column rule: an output column whose name, or any source column it reads
  (`upper(email) AS e` reads `email`), looks like PII or a credential. Every non-NULL cell
  of that column becomes "[REDACTED]".
* Value rule: a text cell that contains an email, IP, internal hostname, API key, JWT,
  password assignment... (privacy_handoff's `find_sensitive`), a US SSN or a card number
  (Luhn-checked) becomes "[REDACTED:<KIND>]".

Limits: a value laundered through a CTE alias and not matching any value pattern (a street
address, a phone number in an aliased column) can pass. Use database views or column
grants for hard guarantees; this layer stops the common, accidental leaks.
"""

from __future__ import annotations

import re
from typing import Any

from mcp_suite.servers.privacy_handoff.store import find_sensitive

SENSITIVE_COLUMN = re.compile(
    r"(?i)(e_?mail|phone|mobile|fax|ssn|social_?sec|passw|pwd|secret|token|api_?key|"
    r"private_?key|credit_?card|card_?n(o|um)|cvv|iban|account_?n(o|um)|routing|"
    r"birth|dob|address|street|postcode|zip_?code|ip_?addr|salary|tax_?id|passport|"
    r"licen[cs]e_?n|national_?id|first_?name|last_?name|full_?name|surname)"
)
_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_CARD = re.compile(r"\b\d(?:[ -]?\d){12,18}\b")


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch) * (2 if i % 2 else 1)
        total += d - 9 if d > 9 else d
    return total % 10 == 0


def sensitive_value(text: str) -> str | None:
    """The kind of PII/secret found in `text`, else None."""
    found = find_sensitive(text)
    if found:
        return found[0]
    if _SSN.search(text):
        return "SSN"
    for m in _CARD.finditer(text):
        if _luhn(re.sub(r"\D", "", m.group())):
            return "CARD"
    return None


def sensitive_columns(columns: list[str], sources: list[list[str]] | None) -> list[str]:
    """Output columns the column rule redacts."""
    hits = []
    for i, name in enumerate(columns):
        read = sources[i] if sources and i < len(sources) else []
        if any(SENSITIVE_COLUMN.search(n) for n in [name, *read]):
            hits.append(name)
    return hits


def redact_rows(
    columns: list[str], rows: list[list[Any]], sources: list[list[str]] | None = None
) -> tuple[list[list[Any]], list[str], int]:
    """Return (redacted rows, columns redacted by name, number of cells changed)."""
    by_name = set(sensitive_columns(columns, sources))
    masked = [i for i, c in enumerate(columns) if c in by_name]
    changed = 0
    out: list[list[Any]] = []
    for row in rows:
        new = list(row)
        for i, value in enumerate(new):
            if value is None:
                continue
            if i in masked:
                new[i], changed = "[REDACTED]", changed + 1
            elif isinstance(value, str) and (kind := sensitive_value(value)):
                new[i], changed = f"[REDACTED:{kind}]", changed + 1
        out.append(new)
    return out, sorted(by_name), changed
