# MCP 1: Deterministic Tool-Call Auto-Healer Proxy

A middleware MCP server that sits between a client (Claude, an Ollama agent, a Python script) and
**any upstream stdio MCP server**. It discovers the upstream's tools, re-exposes them unchanged,
and repairs every `tools/call` before forwarding it.

```
client ──tools/call──▶ auto_healer ──repaired call──▶ upstream stdio MCP server
       ◀─1-line hint──             ◀──verbose error──
```

## What gets repaired (deterministically)

| Repair kind | Example | Rule |
|---|---|---|
| `tool_rename` | `serch` → `search` | Same matcher as keys, applied to tool names |
| `key_rename` | `filepath` → `path`, `filePath` → `file_path`, `qeury` → `query` | Normalized equality → unique containment → difflib ≥ `--fuzzy-cutoff` (0.75); ambiguous matches are **refused** |
| `key_drop` | unknown key removed | Only when the schema says `additionalProperties: false` |
| `type_coerce` | `"50"`→`50`, `"3.14"`→`3.14`, `"true"/"yes"/"0"`→bool, `5.0`→`5`, `42`→`"42"` | Driven by the property's JSON Schema type; `bool` is never treated as an integer |
| `json_parse` | `'["a","b"]'` → `["a","b"]` | JSON-encoded arrays/objects |
| `array_wrap` | `"urgent"` → `["urgent"]` | Scalar given for an array parameter |
| `enum_normalize` | `"CLOSED"`→`"closed"`, `"In Progress"`→`"in_progress"` | Case-, whitespace- and separator-insensitive, unique match only |

Nested objects, arrays, local `$ref`/`$defs`, `anyOf`/`oneOf` (e.g. `Optional[int]`) and `allOf`
are handled. JSON Schema 2020-12 extras (0.3.0):

* **Tagged unions.** When the branches of an `anyOf`/`oneOf` each pin a tag property with
  `const` or a one-value `enum` (`{"kind": "square", ...}`), the value is healed against the
  branch its tag selects, not the first branch. Tag casing is normalized (`"SQUARE"` →
  `"square"`).
* **Tuples.** `prefixItems` arrays are healed position by position; extra items follow `items`.
* **`dependentRequired`.** Not repairable (the proxy can't invent a value), so a missing
  dependent argument gets a clear hint: `Missing required arg 'X' (needed when 'Y' is given)`.

Property tests (`hypothesis`) check two rules over generated schemas: valid arguments come
back unchanged, and corrupted arguments heal back to the original. After healing, arguments are validated with `jsonschema`. If they are still invalid,
the proxy answers immediately with a one-line hint and doesn't spend an upstream round trip.

## Resilience and pass-through

| Situation | What the proxy does |
|---|---|
| Upstream process **died while idle** (crash, OOM, killed) | Detected at EOF. The next call restarts it first, then forwards normally, and the result carries `_meta.auto_healer.upstream_restarted: true`. |
| Upstream **died during a call** | Restarts it, but does **not** replay the call (it may have partly run). The client gets: `Upstream server crashed while running 'X' and was restarted; the call may have partly run, so retry it only if that is safe.` |
| Upstream can't be restarted within `--restart-timeout` (30s) | One-line error. Each later call tries again. |
| Upstream **crash-loops**: more than `--max-restarts` (5) restarts within `--restart-window` (60s) | Circuit breaker opens for one window. Calls fail fast, without spawning a process, with the restart count, the last error and when the next attempt is allowed. Then it closes and the next call restarts the upstream. `--max-restarts 0` turns the breaker off. |
| Upstream sends `notifications/tools/list_changed` | The tool list is re-read before the next call is routed, and the notification is forwarded to the client (likewise for resources and prompts). |
| Client lists or reads **resources / resource templates / prompts** | Passed through unchanged. Empty lists if the upstream has none. |
| Client sends W3C trace context in `_meta` | `traceparent`, `tracestate` and `baggage` are forwarded to the upstream call; nothing else from `_meta` is (e.g. `model_id` stays in the proxy). |

The upstream connection lives in one supervisor task (`upstream.py`), because anyio cancel
scopes must be entered and exited by the same task. Request handlers only signal it.

## Error compression

Verbose upstream errors are reduced to one actionable line, for example:

| Upstream sent | Client receives |
|---|---|
| 6-line Pydantic dump `1 validation error for ... Input should be 'low', 'medium' or 'high' [type=literal_error, input_value='urgent' ...]` | `Invalid arg 'priority': expected one of ['low', 'medium', 'high'], got 'urgent'` |
| 20-line chained Python traceback | `ConnectionError: could not connect to database 'prod': missing config` |
| jsonschema failure (local validation) | `Missing required arg 'query'` / `Invalid arg 'limit': expected integer, got str 'x'` |

## Tools

All upstream tools, plus:

### `get_healer_telemetry`

Input schema:

```json
{
  "type": "object",
  "properties": {
    "limit":       {"type": "integer", "minimum": 0, "maximum": 500, "default": 20},
    "tool":        {"type": "string"},
    "since_hours": {"type": "number"}
  },
  "additionalProperties": false
}
```

Output (`structuredContent`):

```json
{
  "total_calls": 6,
  "counts": {"clean_pass": 0, "healed_pass": 3, "failed": 3},
  "heal_rate": 0.5,
  "failure_rate": 0.5,
  "top_repairs": [{"kind": "type_coerce", "count": 4}, {"kind": "key_rename", "count": 3}],
  "by_model": [{"model_id": "demo-llm", "calls": 6, "failed": 3, "healed": 3}],
  "error_chars_saved": 1147,
  "recent": [{"id": 6, "ts": 1764485457.1, "tool": "connect_db", "status": "failed",
              "stage": "upstream", "repairs": [], "model_id": "demo-llm",
              "latency_ms": 3.2, "error_hint": "ConnectionError: ..."}]
}
```

Healed successful calls also carry `_meta.auto_healer.repairs` in the result, listing every repair applied.
Retention: `--telemetry-days N` (or `HEALER_TELEMETRY_DAYS`) deletes older rows at startup
and every 500 calls.

## Telemetry (SQLite)

Table `healer_calls`: `ts, tool, status (clean_pass|healed_pass|failed), stage
(routing|validation|upstream), repairs (JSON), model_id, client, latency_ms, error_hint,
raw_error_chars, hint_chars`. `model_id` resolves in this order: per-call `_meta.model_id`,
then `--model-id` / `$HEALER_MODEL_ID`, then the client's `clientInfo.name`.

## CLI

```text
mcp-auto-healer [--transport stdio|streamable-http] [--host H] [--port 8101] [--auth-token T]
                [--db PATH] [--model-id ID] [--fuzzy-cutoff 0.75]
                [--no-local-validation] [--telemetry-days N] [--restart-timeout 30]
                [--max-restarts 5] [--restart-window 60]
                [--upstream-cwd DIR] [--upstream-env KEY=VALUE ...]
                -- <upstream command> [upstream args...]
# or: --upstream "<command string>"   /   $HEALER_UPSTREAM
# env: HEALER_DB, HEALER_MODEL_ID, HEALER_UPSTREAM, HEALER_TELEMETRY_DAYS, MCP_AUTH_TOKEN
```

## Claude Desktop (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "filesystem-healed": {
      "command": "/ABSOLUTE/PATH/mcp-suite/.venv/bin/mcp-auto-healer",
      "args": [
        "--model-id", "claude-desktop",
        "--",
        "npx", "-y", "@modelcontextprotocol/server-filesystem", "/Users/me/projects"
      ]
    }
  }
}
```

## Claude Code

```bash
claude mcp add filesystem-healed -- /ABSOLUTE/PATH/mcp-suite/.venv/bin/mcp-auto-healer \
  --model-id claude-code -- npx -y @modelcontextprotocol/server-filesystem "$HOME/projects"

# over HTTP (bearer token recommended; required in practice off loopback)
MCP_AUTH_TOKEN=change-me mcp-auto-healer --transport streamable-http --port 8101 -- python my_server.py &
claude mcp add --transport http filesystem-healed http://127.0.0.1:8101/mcp \
  --header "Authorization: Bearer change-me"
```

## Python MCP client

```python
import sys, anyio
from mcp import ClientSession, StdioServerParameters, stdio_client

params = StdioServerParameters(
    command=sys.executable,
    args=[
        "-m",
        "mcp_suite.servers.auto_healer",
        "--model-id",
        "qwen3:4b",
        "--",
        sys.executable,
        "examples/dummy_upstream_server.py",
    ],
)


async def main() -> None:
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        # A small model's typical mistakes: wrong key, stringified int, wrong enum case
        res = await s.call_tool("read_file", {"filepath": "/var/log/app.log", "maxLines": "20"})
        print(res.content[0].text, res.meta["auto_healer"]["repairs"])
        res = await s.call_tool(
            "set_status", {"ticket_id": "7", "status": "CLOSED"}, meta={"model_id": "llama3.2"}
        )
        print((await s.call_tool("get_healer_telemetry", {})).structured_content["counts"])


anyio.run(main)
```

Full example: [`examples/auto_healer_client.py`](../../examples/auto_healer_client.py).

## Caveats

* Local pre-validation trusts the upstream's `inputSchema`. If that schema is stricter than what
  the upstream actually accepts, calls the upstream would have accepted are rejected locally.
  Use `--no-local-validation` for such upstreams.
* Under `streamable-http`, each HTTP session gets its own upstream subprocess, so sessions are isolated.
* List-changed forwarding uses the classic `notifications/*/list_changed` messages. Upstreams
  that announce changes only through the newer `subscriptions/listen` stream are still picked
  up, because the proxy re-reads the tool list on every `tools/list` and on unknown tool names.
* A restart gives the upstream a fresh process, so any in-memory upstream state is lost.
