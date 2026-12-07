"""Capacity probing: the pure heuristic plus live probes on this machine."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import httpx
import psutil

from mcp_suite.servers.local_batch.capacity import (
    GpuInfo,
    compute_safe_concurrency,
    get_capacity,
    probe_gpus,
    probe_ollama,
)
from tests.conftest import OLLAMA_URL, stdio_session

CPU_HOST: dict[str, Any] = {"gpus": [], "ram_total_mb": 32000, "physical_cores": 6}


def test_cpu_host_is_compute_limited() -> None:
    d = compute_safe_concurrency(
        **CPU_HOST,
        ram_available_mb=20000,
        model_size_mb=3000,
        model_loaded=True,
        server_parallel=None,
        max_parallel=None,
    )
    assert d["accelerator"] == "cpu"
    assert d["caps"]["compute"] == 2
    assert d["safe_concurrency"] == 2
    assert d["model_load_mb"] == 0


def test_unloaded_model_reserves_memory_and_pressure_forces_serial() -> None:
    d = compute_safe_concurrency(
        **CPU_HOST,
        ram_available_mb=7000,
        model_size_mb=3000,
        model_loaded=False,
        server_parallel=None,
        max_parallel=None,
    )
    # 7000 - 4800 headroom - 3600 load < 0 -> memory cap 0 -> run serially with a warning
    assert d["caps"]["memory"] == 0
    assert d["safe_concurrency"] == 1
    assert any("WARNING" in r for r in d["reasoning"])


def test_gpu_host_is_memory_limited() -> None:
    gpus = [GpuInfo(0, "RTX", total_mb=24000, used_mb=20000, free_mb=4000)]
    d = compute_safe_concurrency(
        gpus=gpus,
        ram_total_mb=64000,
        ram_available_mb=60000,
        physical_cores=16,
        model_size_mb=5000,
        model_loaded=True,
        server_parallel=None,
        max_parallel=None,
    )
    # (4000 - 2400 headroom) / 750 per slot = 2
    assert d["accelerator"] == "gpu"
    assert d["per_slot_mb"] == 750
    assert d["safe_concurrency"] == 2


def test_operator_and_server_caps_apply() -> None:
    gpus = [GpuInfo(0, "A100", total_mb=80000, used_mb=0, free_mb=80000)]
    base: dict[str, Any] = {
        "gpus": gpus,
        "ram_total_mb": 64000,
        "ram_available_mb": 60000,
        "physical_cores": 32,
        "model_size_mb": 4000,
        "model_loaded": True,
    }
    assert (
        compute_safe_concurrency(**base, server_parallel=None, max_parallel=None)[
            "safe_concurrency"
        ]
        == 8
    )
    assert (
        compute_safe_concurrency(**base, server_parallel=3, max_parallel=None)["safe_concurrency"]
        == 3
    )
    assert (
        compute_safe_concurrency(**base, server_parallel=None, max_parallel=1)["safe_concurrency"]
        == 1
    )


async def test_probe_gpus_on_this_machine() -> None:
    gpus, note = await probe_gpus()
    if shutil.which("nvidia-smi") is None:
        assert gpus == [] and note == "nvidia-smi not found (CPU fallback)"
    else:
        assert gpus or note


async def test_probe_ollama_unreachable_is_graceful() -> None:
    async with httpx.AsyncClient(timeout=2) as client:
        info = await probe_ollama(client, "http://127.0.0.1:9")  # discard port: nothing listens
    assert info["reachable"] is False
    assert "error" in info
    assert info["loaded_models"] == []


async def test_get_capacity_live_on_this_machine() -> None:
    cap = await get_capacity(OLLAMA_URL, model=None)
    vm = psutil.virtual_memory()
    assert cap["ram"]["total_mb"] == vm.total // (1024 * 1024)
    assert 0 < cap["ram"]["available_mb"] <= cap["ram"]["total_mb"]
    assert cap["cpu"]["logical_cores"] == psutil.cpu_count()
    assert 1 <= cap["safe_concurrency"] <= 16
    assert cap["accelerator"] == ("gpu" if cap["gpus"] else "cpu")
    assert isinstance(cap["reasoning"], list) and cap["reasoning"]


async def test_get_capacity_for_installed_model(ollama_model: str) -> None:
    cap = await get_capacity(OLLAMA_URL, model=ollama_model)
    assert cap["ollama"]["reachable"] is True
    assert cap["model_installed"] is True
    assert cap["model_size_mb"] > 100
    assert cap["safe_concurrency"] >= 1


async def test_get_local_capacity_tool_over_stdio(tmp_path: Path) -> None:
    async with stdio_session(
        ["-m", "mcp_suite.servers.local_batch", "--output-dir", str(tmp_path)]
    ) as session:
        result = await session.call_tool("get_local_capacity", {"max_parallel": 1})
        assert not result.is_error
        assert result.structured_content["safe_concurrency"] == 1
