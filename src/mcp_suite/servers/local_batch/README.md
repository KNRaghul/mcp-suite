# MCP 3: Hardware-Aware Local Batch & Schema-Verified Queue

A controlled local inference queue for **Ollama** (native API) or any **OpenAI-compatible**
server (vLLM, LM Studio, Ollama's `/v1`). It sizes concurrency to the real hardware, so bulk jobs
don't OOM, and it enforces a JSON Schema on every output, with retries and deterministic fallback.
Full results go to a JSONL file. The calling LLM gets back only a compact summary, the anomaly
list and the file path, which saves context tokens.

## How a batch runs

```
probe capacity ─▶ safe cap ─▶ asyncio.Semaphore(min(requested, safe))
   per item: render prompt ─▶ generate ─▶ strip <think>/``` ─▶ json.loads ─▶ jsonschema
             invalid? retry with the validator's error fed back (max_retries)
             still invalid? fallback: null_fill | flag_anomaly
   each finished row ─▶ appended to batches/<batch_id>.jsonl.partial + progress notification
─▶ write batches/<batch_id>.jsonl (sorted, atomic), remove .partial + .meta.json ─▶ return summary
```

**Crash safety and resume.** A `<batch_id>.meta.json` manifest pins the SHA-256 of the item
list. If the server, the model or the machine dies mid-batch, every finished row is already on
disk. Call `run_verified_batch` or `start_batch` again with the **same items** and
`resume_batch_id=<id>`, and only the missing rows are re-run. A torn last line is ignored. A
different item list is refused.

**Long batches.** `run_verified_batch` blocks and sends `notifications/progress` per item
(when the client asks for progress). If a batch might outlast the client's tool timeout, use
`start_batch` → `get_batch_status` (→ `cancel_batch`). The background job keeps running between
calls.

### Safe-concurrency heuristic (`capacity.py`)

| Term | GPU host | CPU-only host |
|---|---|---|
| pool | free VRAM summed over GPUs (`nvidia-smi`) | available RAM (`psutil`) |
| headroom | max(1 GiB, 10% total VRAM) | max(2 GiB, 15% total RAM) |
| model_load | 0 if loaded (`/api/ps`), else size from `/api/tags` × 1.2 | same |
| per_slot | max(256 MiB, 15% of model size), or 512 MiB if unknown | same |
| compute cap | 8 | physical_cores // 3, clamped 1–4 |

`safe = clamp(min(floor((pool − headroom − model_load) / per_slot), compute cap,
$OLLAMA_NUM_PARALLEL, max_parallel), 1, 16)`. Under memory pressure it falls back to 1 and adds
a warning. The `reasoning` field explains every number.

## Tools

### `get_local_capacity`
| Arg | Type | Default | Notes |
|---|---|---|---|
| `model` | `string \| null` | `null` | Plan for this model (its size and loaded state feed the budget) |
| `max_parallel` | `integer 1–64 \| null` | `null` | Operator ceiling |

Returns `{accelerator, safe_concurrency, caps{memory,compute,hard_max,...}, per_slot_mb,
headroom_mb, model_load_mb, reasoning[], model, model_size_mb, model_loaded, model_installed,
ram{total_mb,available_mb,percent_used}, cpu{physical_cores,logical_cores,load_avg_1m},
gpus[{index,name,total_mb,used_mb,free_mb}], gpu_note, ollama{base_url,reachable,version,
loaded_models[],installed_models[]}}`.

### `run_verified_batch`
| Arg | Type | Default | Notes |
|---|---|---|---|
| `items` **(required)** | `array` | | Strings or objects; objects fill `{field}` placeholders |
| `prompt_template` **(required)** | `string` | | `{field}` and/or `{item}` (whole item as JSON). Literal JSON braces are safe |
| `json_schema` **(required)** | `object \| string` | | JSON Schema for every output; a JSON string is accepted too |
| `model` | `string \| null` | server `--default-model` | |
| `fallback_mode` | `"null_fill" \| "flag_anomaly"` | `flag_anomaly` | `null_fill` keeps top-level fields that individually validate and nulls the rest |
| `max_retries` | `integer 0–5` | `2` | Each retry includes the validator's error |
| `concurrency` | `integer 1–64 \| null` | safe cap | Always capped at the safe value |
| `temperature` | `number 0–2` | `0.0` | |
| `max_tokens` | `integer 16–8192` | `512` | |
| `format_mode` | `"schema" \| "json" \| "none"` | `schema` | `schema` = constrained decoding (Ollama `format`, OpenAI `response_format`) |
| `resume_batch_id` | `string \| null` | `null` | Finish an interrupted batch. Pass the same `items`. |

Returns:

```json
{
  "batch_id": "batch-20261130-122033-8454af", "backend": "ollama", "model": "qwen3:4b",
  "total": 3, "counts": {"ok": 3, "retried_ok": 0, "null_filled": 0, "anomaly": 0},
  "success_rate": 1.0, "total_attempts": 3, "concurrency_used": 2, "peak_in_flight": 2,
  "elapsed_s": 12.79, "avg_item_latency_ms": 8534.7, "fallback_mode": "null_fill",
  "output_path": "/home/me/.local/share/mcp-suite/batches/batch-20261130-122033-8454af.jsonl",
  "anomalies": [], "anomalies_truncated": false, "safe_concurrency": 2, "accelerator": "cpu"
}
```

Each JSONL line: `{index, status, output, attempts, errors[], latency_ms, input, raw_last}`.
`raw_last` is kept only for `null_filled` / `anomaly` rows, for debugging.

### `start_batch`
Same arguments as `run_verified_batch` (including `resume_batch_id`). It returns right away
with `{batch_id, status: "running", completed, total, counts, concurrency_used, elapsed_s,
poll_with}`. Schema and model errors are still reported synchronously.

### `get_batch_status`
| Arg | Type |
|---|---|
| `batch_id` **(required)** | `string` |

Returns `{batch_id, status, completed, total, counts, concurrency_used, elapsed_s}`, plus
`summary` (the full `run_verified_batch` summary) when `status` is `done`, `error` when
`failed`, and `resume_hint` when `failed` or `cancelled`. After a server restart, batches are
found on disk: `done` if the JSONL exists, or `interrupted` with `completed`/`total` if only
partial rows exist.

`start_batch`, `get_batch_status` and `cancel_batch` also return a `task` object in the MCP
task shape, so task-aware clients can poll it generically:

```json
"task": {"taskId": "b-…", "status": "working", "statusMessage": "12/40 items",
         "createdAt": "2026-12-07T10:00:00.000+00:00",
         "lastUpdatedAt": "2026-12-07T10:00:09.412+00:00",
         "ttl": null, "pollInterval": 1000}
```

| Batch `status` | `task.status` |
|---|---|
| `running` | `working` (with `pollInterval: 1000`) |
| `done` | `completed` |
| `failed` | `failed` (message includes the error) |
| `cancelled` | `cancelled` |
| `interrupted` | `failed`, with `resumable with resume_batch_id=…` in the message |

### `cancel_batch`
| Arg | Type |
|---|---|
| `batch_id` **(required)** | `string` |

Stops a running background batch. Finished rows are kept, so it can be resumed.

### `read_batch_results`
| Arg | Type | Default |
|---|---|---|
| `batch_id` **(required)** | `string` | |
| `offset` | `integer ≥ 0` | `0` |
| `limit` | `integer 1–200` | `20` |
| `status` | `"ok" \| "retried_ok" \| "null_filled" \| "anomaly" \| null` | `null` |

Returns `{path, offset, returned, matched, rows[]}`, plus `partial: true` while the batch is
still running or interrupted (rows come in completion order). Only files inside the output
directory can be read, so path traversal is rejected.

## CLI

```text
mcp-local-batch [--backend ollama|openai] [--base-url URL] [--probe-url URL]
                [--default-model NAME] [--output-dir DIR] [--max-items 1000]
                [--request-timeout 300] [--transport stdio|streamable-http] [--port 8103]
                [--auth-token T]
# env: LOCAL_BATCH_BACKEND, LOCAL_BATCH_BASE_URL (or OLLAMA_HOST), LOCAL_BATCH_PROBE_URL,
#      LOCAL_BATCH_MODEL, LOCAL_BATCH_OUTPUT_DIR, LOCAL_BATCH_API_KEY, MCP_AUTH_TOKEN
```

vLLM example: `mcp-local-batch --backend openai --base-url http://gpu-box:8000 --default-model Qwen/Qwen3-8B`.
Capacity probing still uses Ollama's `/api/ps` at `--probe-url`. When none is reachable, it reports
`reachable: false` and sizes from RAM and VRAM alone.

## Claude Desktop (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "local-batch": {
      "command": "/ABSOLUTE/PATH/mcp-suite/.venv/bin/mcp-local-batch",
      "args": ["--default-model", "qwen3:4b"],
      "env": {"LOCAL_BATCH_BASE_URL": "http://127.0.0.1:11434"}
    }
  }
}
```

## Claude Code

```bash
claude mcp add local-batch -e LOCAL_BATCH_BASE_URL=http://127.0.0.1:11434 \
  -- /ABSOLUTE/PATH/mcp-suite/.venv/bin/mcp-local-batch --default-model qwen3:4b

# as a microservice (set a token before binding 0.0.0.0)
MCP_AUTH_TOKEN=change-me mcp-local-batch --transport streamable-http --host 0.0.0.0 --port 8103
claude mcp add --transport http local-batch http://127.0.0.1:8103/mcp \
  --header "Authorization: Bearer change-me"
```

## Python MCP client

```python
import sys, anyio
from mcp import ClientSession, StdioServerParameters, stdio_client

params = StdioServerParameters(command=sys.executable, args=["-m", "mcp_suite.servers.local_batch"])
schema = {
    "type": "object",
    "required": ["sentiment"],
    "properties": {"sentiment": {"enum": ["positive", "negative", "neutral"]}},
}


async def main() -> None:
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        cap = (await s.call_tool("get_local_capacity", {"model": "qwen3:4b"})).structured_content
        print(cap["safe_concurrency"], cap["reasoning"])
        res = await s.call_tool(
            "run_verified_batch",
            {
                "items": [{"review": "Love it"}, {"review": "Broke in a day"}],
                "prompt_template": "Sentiment of this review: {review}",
                "json_schema": schema,
                "model": "qwen3:4b",
                "fallback_mode": "null_fill",
            },
        )
        summary = res.structured_content
        rows = await s.call_tool("read_batch_results", {"batch_id": summary["batch_id"]})
        print(summary["counts"], rows.structured_content["rows"])


anyio.run(main)
```

Full example: [`examples/local_batch_client.py`](../../examples/local_batch_client.py).

## Caveats (observed on the development machine)

* **Ollama 0.13.5 + qwen3-vl models** ignore `think: false` on `/api/generate` and put the
  constrained JSON in the `thinking` field, leaving `response` empty. The Ollama backend falls back
  to `thinking` when `response` is empty. That text is still parsed and validated like any other output.
* **Thinking models on OpenAI-compatible `/v1`** (Ollama 0.13.5) spend tokens on reasoning before
  the JSON. `reasoning_effort`, `think` and `chat_template_kwargs` were all ignored. Give
  `max_tokens` headroom (about 1,500) or use the native `ollama` backend.
* On CPU-only hosts the compute cap (physical cores // 3) usually binds before memory does.
  Loading a second model shrinks available RAM, so the cap tracks live memory pressure.
* Background jobs live in the server process. If the process exits, the job stops: it
  shows up as `interrupted`, and you resume it with `resume_batch_id`.
* Rows from a resumed batch keep the attempts and latency of the run that produced them.
  `elapsed_s` and `peak_in_flight` in the summary cover only the resumed run.
