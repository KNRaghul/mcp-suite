"""Live hardware probing and safe-concurrency computation for local inference.

Sources: psutil (RAM/CPU), `nvidia-smi` (VRAM; skipped gracefully when absent) and
Ollama's `GET /api/ps` (loaded models) / `GET /api/tags` (installed model sizes).

Concurrency heuristic (documented so operators can reason about it):
    pool        = free VRAM summed over GPUs, or available system RAM on CPU-only hosts
    headroom    = max(1 GiB, 10% of total VRAM) on GPU, max(2 GiB, 15% of total RAM) on CPU
    model_load  = 0 if the model is already loaded, else its on-disk size * 1.2
    per_slot    = KV-cache/activation estimate per parallel request:
                  max(256 MiB, 15% of model size), or 512 MiB when the model is unknown
    memory_cap  = floor((pool - headroom - model_load) / per_slot)
    compute_cap = 8 on GPU; on CPU, physical_cores // 3 clamped to 1..4
    safe        = clamp(min(memory_cap, compute_cap, OLLAMA_NUM_PARALLEL?, max_parallel?), 1, 16)
"""

from __future__ import annotations

import asyncio
import math
import os
import shutil
from dataclasses import asdict, dataclass
from typing import Any

import httpx
import psutil

from mcp_suite.shared.log import get_logger

log = get_logger("local_batch.capacity")
MIB = 1024 * 1024
HARD_MAX_CONCURRENCY = 16


@dataclass(frozen=True)
class GpuInfo:
    index: int
    name: str
    total_mb: int
    used_mb: int
    free_mb: int


async def probe_gpus(timeout_s: float = 5.0) -> tuple[list[GpuInfo], str | None]:
    """Query nvidia-smi. Returns ([], reason) when no NVIDIA GPU/driver is available."""
    exe = shutil.which("nvidia-smi")
    if exe is None:
        return [], "nvidia-smi not found (CPU fallback)"
    try:
        proc = await asyncio.create_subprocess_exec(
            exe,
            "--query-gpu=index,name,memory.total,memory.used,memory.free",
            "--format=csv,noheader,nounits",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout_s)
    except (OSError, TimeoutError) as exc:
        return [], f"nvidia-smi failed: {exc}"
    if proc.returncode != 0:
        return [], f"nvidia-smi exited {proc.returncode}: {err.decode(errors='replace').strip()}"
    gpus: list[GpuInfo] = []
    for line in out.decode().strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) != 5:
            continue
        try:
            gpus.append(
                GpuInfo(int(parts[0]), parts[1], int(parts[2]), int(parts[3]), int(parts[4]))
            )
        except ValueError:
            continue
    return gpus, None if gpus else "nvidia-smi reported no GPUs"


async def probe_ollama(client: httpx.AsyncClient, base_url: str) -> dict[str, Any]:
    """Return Ollama reachability, version, loaded models (/api/ps) and installed sizes (/api/tags)."""
    info: dict[str, Any] = {
        "base_url": base_url,
        "reachable": False,
        "loaded_models": [],
        "installed": {},
    }
    try:
        version = await client.get(f"{base_url}/api/version")
        version.raise_for_status()
        info["version"] = version.json().get("version")
        ps = await client.get(f"{base_url}/api/ps")
        ps.raise_for_status()
        tags = await client.get(f"{base_url}/api/tags")
        tags.raise_for_status()
    except (httpx.HTTPError, ValueError) as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"
        return info
    info["reachable"] = True
    info["loaded_models"] = [
        {
            "name": m.get("name"),
            "size_mb": round(m.get("size", 0) / MIB),
            "vram_mb": round(m.get("size_vram", 0) / MIB),
            "expires_at": m.get("expires_at"),
        }
        for m in ps.json().get("models", [])
    ]
    info["installed"] = {
        m.get("name"): round(m.get("size", 0) / MIB) for m in tags.json().get("models", [])
    }
    return info


def _model_key(name: str) -> str:
    return name if ":" in name else f"{name}:latest"


def compute_safe_concurrency(
    *,
    gpus: list[GpuInfo],
    ram_total_mb: int,
    ram_available_mb: int,
    physical_cores: int,
    model_size_mb: int | None,
    model_loaded: bool,
    server_parallel: int | None,
    max_parallel: int | None,
    per_slot_mb: int | None = None,
) -> dict[str, Any]:
    """Pure function implementing the module-level heuristic. Returns cap plus reasoning."""
    reasons: list[str] = []
    if gpus:
        accelerator = "gpu"
        pool = sum(g.free_mb for g in gpus)
        headroom = max(1024, int(0.10 * sum(g.total_mb for g in gpus)))
        compute_cap = 8
        reasons.append(f"GPU pool: {pool} MiB free VRAM across {len(gpus)} GPU(s)")
    else:
        accelerator = "cpu"
        pool = ram_available_mb
        headroom = max(2048, int(0.15 * ram_total_mb))
        compute_cap = max(1, min(4, physical_cores // 3))
        reasons.append(f"CPU-only: pool is {pool} MiB available RAM; compute cap {compute_cap}")

    model_load = 0
    if model_size_mb is not None and not model_loaded:
        model_load = int(model_size_mb * 1.2)
        reasons.append(f"model not loaded yet: reserving {model_load} MiB to load it")
    slot = per_slot_mb or (max(256, int(0.15 * model_size_mb)) if model_size_mb else 512)
    budget = pool - headroom - model_load
    memory_cap = math.floor(budget / slot) if budget > 0 else 0
    reasons.append(
        f"memory cap: ({pool} - {headroom} headroom - {model_load} load) / {slot} per slot = {memory_cap}"
    )
    caps = {"memory": memory_cap, "compute": compute_cap, "hard_max": HARD_MAX_CONCURRENCY}
    if server_parallel:
        caps["OLLAMA_NUM_PARALLEL"] = server_parallel
    if max_parallel:
        caps["max_parallel"] = max_parallel
    safe = max(1, min(caps.values()))
    if memory_cap < 1:
        reasons.append("WARNING: memory pressure; running serially and the model may not fit")
    limiting = min(caps, key=lambda k: caps[k])
    reasons.append(f"safe concurrency {safe} (limited by {limiting})")
    return {
        "accelerator": accelerator,
        "safe_concurrency": safe,
        "caps": caps,
        "per_slot_mb": slot,
        "headroom_mb": headroom,
        "model_load_mb": model_load,
        "reasoning": reasons,
    }


async def get_capacity(
    base_url: str,
    model: str | None = None,
    max_parallel: int | None = None,
    per_slot_mb: int | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Probe everything and compute the safe concurrency for `model` (or in general)."""
    own_client = client is None
    http = client or httpx.AsyncClient(timeout=httpx.Timeout(5.0))
    try:
        (gpus, gpu_note), ollama = await asyncio.gather(probe_gpus(), probe_ollama(http, base_url))
    finally:
        if own_client:
            await http.aclose()

    vm = psutil.virtual_memory()
    physical = psutil.cpu_count(logical=False) or psutil.cpu_count() or 1
    model_size = None
    loaded = False
    if model:
        key = _model_key(model)
        model_size = ollama["installed"].get(key) or ollama["installed"].get(model)
        loaded = any(m["name"] in (model, key) for m in ollama["loaded_models"])
    env_parallel = os.environ.get("OLLAMA_NUM_PARALLEL")
    server_parallel = int(env_parallel) if env_parallel and env_parallel.isdigit() else None

    decision = compute_safe_concurrency(
        gpus=gpus,
        ram_total_mb=vm.total // MIB,
        ram_available_mb=vm.available // MIB,
        physical_cores=physical,
        model_size_mb=model_size,
        model_loaded=loaded,
        server_parallel=server_parallel,
        max_parallel=max_parallel,
        per_slot_mb=per_slot_mb,
    )
    return {
        **decision,
        "model": model,
        "model_size_mb": model_size,
        "model_loaded": loaded,
        "model_installed": model_size is not None if model else None,
        "ram": {
            "total_mb": vm.total // MIB,
            "available_mb": vm.available // MIB,
            "percent_used": vm.percent,
        },
        "cpu": {
            "physical_cores": physical,
            "logical_cores": psutil.cpu_count(),
            "load_avg_1m": round(os.getloadavg()[0], 2) if hasattr(os, "getloadavg") else None,
        },
        "gpus": [asdict(g) for g in gpus],
        "gpu_note": gpu_note,
        "ollama": {k: v for k, v in ollama.items() if k != "installed"}
        | {"installed_models": sorted(ollama["installed"])},
    }
