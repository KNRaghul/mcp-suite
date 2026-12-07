# MCP 2: Tiered-Privacy Cross-LLM Handoff Bridge

Shared working memory for handing a task back and forth between a **cloud LLM** (Claude) and a
**local LLM** (Ollama, vLLM, a Python agent) without leaking sensitive data to the cloud.

Run two processes against the **same SQLite file**:

```
Claude ──▶ mcp-privacy-handoff --mode cloud ─┐
                                             ├──▶ handoff.db (WAL)
Ollama ──▶ mcp-privacy-handoff --mode local ─┘
```

## Task State Envelope

```json
{
  "task_id": "inc-42",
  "goal": "Fix payment timeouts",           "goal_tier": "public",
  "status": "open",
  "verified_facts":      [{"id": 1, "tier": "local_only", "value": "[HOST_1]", "kind": "HOST", "label": "primary DB host"}],
  "rejected_hypotheses": [{"id": 6, "tier": "public", "value": "Network partition between AZs"}],
  "git_diff_refs":       [{"id": 7, "tier": "public", "value": "a1b2c3d: raise pool size to 50"}],
  "next_steps":          [{"id": 8, "tier": "public", "value": "Restart pgbouncer on [HOST_1]", "source": "cloud"}],
  "redaction": {"tokens_in_view": ["[HOST_1]"], "note": "..."}
}
```

## Privacy model

* Every item and the goal has a tier, `public` or `local_only`.
* **Tokens are minted on write.** The first time a `local_only` value is stored, it gets a
  deterministic token `[KIND_n]` (`[HOST_1]`, `[SECRET_1]`, `[TABLE_1]`, `[EMAIL_1]`, `[PATH_1]`,
  `[URL_1]`, `[GOAL_1]`). The same value, matched by SHA-256, always gets the same token, across
  tasks, restarts and processes. The kind is auto-detected unless you pass `kind`.
* **Cloud mode** replaces every `local_only` value with its token. It also **scrubs every known
  local-only value out of all public text**, case-insensitively, so
  `"p99 4.2s on DB-PROD-01.CORP.INTERNAL"` becomes `"p99 4.2s on [HOST_1]"`.
* **Local mode** returns real values and re-hydrates tokens found in any text, so a
  cloud-written step like `"restart [HOST_1]"` comes back as `"restart db-prod-01.corp.internal"`.
* Tiers only tighten. Re-adding a value as `public` never un-hides it, and a `local_only` goal
  can't be downgraded without replacing its text.
* `resolve_token` is **registered only in local mode**, so a cloud client never sees it.
* **Secret scan (safety net).** Suppose a value or goal is written as `public`, and *after*
  known local-only values are tokenized it still looks sensitive: an email, an IP, an internal
  hostname (`*.internal`, `*.corp`, `*.local`...), an AWS/`sk-`/GitHub/Slack key, a JWT, a
  private-key block, `password=...`, or a URL with credentials. It is then stored as
  `local_only`, and the response says `tier_auto_upgraded: true` plus an `upgrade_reason`.
  Already-registered secrets keep their context: `"p99 on db-prod-01.corp.internal"` stays
  public and renders as `"p99 on [HOST_1]"`.
* **Host variants (opt-in, `--scrub-variants`).** Minting `db-prod-01.corp.internal` also
  registers `db-prod-01` and `db-prod-01.corp` as aliases of `[HOST_1]`. URL hosts work the
  same way. Single generic labels (`db`, `api`, `www`...) and variants under 4 characters are
  skipped.
* **Encryption at rest (opt-in, `HANDOFF_KEY`).** Goals, item values, token values and aliases
  are Fernet-encrypted, and lookup digests become keyed HMAC-SHA256. The DB records its mode:
  opening it with the wrong key, without the key, or adding a key to an existing plaintext DB
  is refused with a clear error. Generate a key with
  `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`
  and give **both** processes the same key. It needs `pip install "mcp-suite[encryption]"`.

## Tools

| Tool | Required args | Optional args | Returns |
|---|---|---|---|
| `create_or_update_task` | (none; `goal` is required when creating) | `goal: str`, `task_id: str`, `goal_tier: "public"\|"local_only"`, `status: "open"\|"blocked"\|"done"` | the envelope (as this mode sees it), plus `goal_tier_auto_upgraded` / `upgrade_reason` when the secret scan kicked in |
| `add_task_fact` | `task_id: str`, `section: "verified_facts"\|"rejected_hypotheses"\|"git_diff_refs"\|"next_steps"`, `value: str` | `tier` (default `"public"`), `kind: str` (token label), `label: str` (public description shown next to a token) | `{task_id, section, item_id, created, tier, tier_kept_stricter, tier_auto_upgraded, upgrade_reason, value}`, where `value` is the token if `local_only` |
| `remove_task_fact` | `task_id: str`, `item_id: int` | (none) | `{task_id, removed, item_id, section, tier, value}`. The token mapping is kept, so the value stays redacted. |
| `get_handoff_state` | `task_id: str` | (none) | the envelope |
| `list_tasks` | (none) | `status`, `limit: int` (1–500, default 50) | `{mode, tasks: [{task_id, goal, status, updated_at, item_counts}]}` |
| `resolve_token` *(local only)* | `token: str` | (none) | `{token, kind, value, created_at}` |
| `get_audit_log` *(local only)* | (none) | `task_id: str`, `limit: int` (1–500, default 50) | `{enabled, entries: [{at, mode, action, task_id, item_id, auto_upgraded, detail}]}`, newest first |

All tools return `structuredContent` plus the same JSON as text. Errors (`Unknown task_id`,
invalid section, ...) come back as `isError` results with one-line messages.

## CLI

```text
mcp-privacy-handoff --mode cloud|local [--db PATH] [--scrub-variants] [--audit]
                    [--transport stdio|streamable-http] [--host H] [--port 8102] [--auth-token T]
# env: HANDOFF_MODE (default cloud: the safe default), HANDOFF_DB (default ~/.local/share/mcp-suite/handoff.db),
#      HANDOFF_KEY (Fernet key: encryption at rest), HANDOFF_SCRUB_VARIANTS=1, HANDOFF_AUDIT=1,
#      MCP_AUTH_TOKEN
# Local mode over HTTP on a non-loopback host refuses to start without an auth token.
```

## Audit trail (0.3.0)

Start either side with `--audit` (or `HANDOFF_AUDIT=1`) and every tool call writes a row to
the `audit_log` table: time, side (`cloud`/`local`), action (`create_task`, `update_task`,
`add_fact`, `remove_fact`, `read_state`, `list_tasks`, `resolve_token`), task id, item id,
whether the secret scan auto-upgraded the tier, and a short detail such as
`section=next_steps tier=local_only`. **Values are never recorded.** Read it from the local
side with `get_audit_log` (the tool doesn't exist on the cloud side). Auditing is off by
default; give both sides the flag to record both.

## Key rotation and migration (0.3.0)

`mcp-handoff-keytool` works on the database offline:

```bash
# 1. Stop BOTH handoff servers (cloud and local).
# 2. Optional backup (consistent even with WAL):
sqlite3 ~/.local/share/mcp-suite/handoff.db ".backup handoff.db.bak"
# 3a. Rotate an encrypted database to a new key:
HANDOFF_KEY=<current> HANDOFF_NEW_KEY=<new> mcp-handoff-keytool rotate [--db PATH]
# 3b. or encrypt a plaintext (v0.1 / v0.2) database:
HANDOFF_NEW_KEY=<new> mcp-handoff-keytool encrypt [--db PATH]
# 4. Restart both servers with HANDOFF_KEY=<new>.
```

Goals, item values, token values and aliases are re-encrypted and every lookup digest is
recomputed in one transaction, so the file ends up entirely on the new key or unchanged (a
wrong current key changes nothing). Keys come only from the environment, never argv. If a
server was left running, it notices the changed key on its next write and refuses it with
`restart it with the new HANDOFF_KEY`, so nothing is written under the old key or in
plaintext. There is deliberately no plaintext export or import.

## Claude Desktop (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "handoff": {
      "command": "/ABSOLUTE/PATH/mcp-suite/.venv/bin/mcp-privacy-handoff",
      "args": ["--mode", "cloud", "--db", "/Users/me/.local/share/mcp-suite/handoff.db"]
    }
  }
}
```

## Claude Code

```bash
claude mcp add handoff -- /ABSOLUTE/PATH/mcp-suite/.venv/bin/mcp-privacy-handoff --mode cloud

# local side as an HTTP service for your Ollama agent (loopback by default)
mcp-privacy-handoff --mode local --transport streamable-http --port 8102
```

## Python MCP client (local side)

```python
import sys, anyio
from mcp import ClientSession, StdioServerParameters, stdio_client

local = StdioServerParameters(
    command=sys.executable, args=["-m", "mcp_suite.servers.privacy_handoff", "--mode", "local"]
)


async def main() -> None:
    async with stdio_client(local) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        await s.call_tool(
            "create_or_update_task", {"task_id": "inc-42", "goal": "Fix payment timeouts"}
        )
        await s.call_tool(
            "add_task_fact",
            {
                "task_id": "inc-42",
                "section": "verified_facts",
                "value": "db-prod-01.corp.internal",
                "tier": "local_only",
                "label": "primary DB host",
            },
        )
        state = await s.call_tool("get_handoff_state", {"task_id": "inc-42"})
        print(state.structured_content)  # real values + their tokens
        print((await s.call_tool("resolve_token", {"token": "[HOST_1]"})).structured_content)


anyio.run(main)
```

Full round trip (local → cloud → local): [`examples/privacy_handoff_client.py`](../../examples/privacy_handoff_client.py).

## Caveats

* Scrubbing matches **registered values** (and, with `--scrub-variants`, their host aliases)
  as substrings, case-insensitively. Other variants are not inferred. The secret scan is a
  pattern safety net: it catches common secret *shapes*, not arbitrary sensitive prose.
  Register known sensitive values explicitly.
* Aliases are written when a value is minted, so the process that writes a value decides
  whether its variants are registered. Give both processes the same `--scrub-variants` setting.
* Values shorter than 6 characters are scrubbed only at alphanumeric boundaries, so that `abc`
  doesn't shred unrelated words. Longer values are scrubbed anywhere.
* `task_id`, section names, tiers, kinds and labels are visible to the cloud by design, and
  labels are not secret-scanned, so don't put secrets in them.
* Without `HANDOFF_KEY`, the SQLite file holds plaintext values. Protect it like any secret
  store, or enable encryption. With encryption, protect the key: it is read only from the
  environment and never from argv.
* `remove_task_fact` deletes the item, not its token, so a value that was ever local-only
  stays redacted for the cloud.
