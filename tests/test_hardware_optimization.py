"""Tests for hardware stability, KV-cache quantization, RAM headroom, and idle unloading."""

from __future__ import annotations

from collections import OrderedDict
import json
from pathlib import Path
import shutil
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest


def test_kv_cache_kwargs_respects_flash_attn_and_config(monkeypatch):
    from llm import manager

    fake_mod = SimpleNamespace(GGML_TYPE_Q8_0=8, GGML_TYPE_Q4_0=2)
    monkeypatch.setattr(manager, "_llama_cpp", fake_mod)

    monkeypatch.setenv("LLM_KV_CACHE_TYPE", "auto")
    assert manager._kv_cache_kwargs(flash_attn=True) == {"type_k": 8, "type_v": 8}
    assert manager._kv_cache_kwargs(flash_attn=False) == {}

    monkeypatch.setenv("LLM_KV_CACHE_TYPE", "q8_0")
    assert manager._kv_cache_kwargs(flash_attn=True) == {"type_k": 8, "type_v": 8}
    # Quantized V requires flash_attn in llama.cpp; CPU only quantizes K.
    assert manager._kv_cache_kwargs(flash_attn=False) == {"type_k": 8}

    monkeypatch.setenv("LLM_KV_CACHE_TYPE", "f16")
    assert manager._kv_cache_kwargs(flash_attn=True) == {}


def test_model_batch_sizes_clamped_and_ordered(monkeypatch):
    from llm import manager

    monkeypatch.setenv("LLM_BATCH_SIZE", "512")
    monkeypatch.setenv("LLM_UBATCH_SIZE", "1024")
    assert manager._model_batch_sizes() == (512, 512)

    monkeypatch.setenv("LLM_BATCH_SIZE", "512")
    monkeypatch.setenv("LLM_UBATCH_SIZE", "256")
    assert manager._model_batch_sizes() == (512, 256)

    monkeypatch.setenv("LLM_BATCH_SIZE", "8")
    monkeypatch.setenv("LLM_UBATCH_SIZE", "4")
    assert manager._model_batch_sizes() == (32, 32)


def test_unload_idle_models_closes_idle_and_skips_active(monkeypatch):
    from llm import manager

    closed = []
    idle_model = SimpleNamespace(close=lambda: closed.append("idle.gguf"))
    busy_model = SimpleNamespace(close=lambda: closed.append("busy.gguf"))
    fresh_model = SimpleNamespace(close=lambda: closed.append("fresh.gguf"))

    busy_lock = threading.Lock()
    busy_lock.acquire()
    try:
        cache = OrderedDict(
            [
                ("idle.gguf", idle_model),
                ("busy.gguf", busy_model),
                ("fresh.gguf", fresh_model),
            ]
        )
        now = time.monotonic()
        monkeypatch.setattr(manager, "llama_models_cache", cache)
        monkeypatch.setattr(
            manager,
            "_model_inference_locks",
            {
                "idle.gguf": threading.Lock(),
                "busy.gguf": busy_lock,
                "fresh.gguf": threading.Lock(),
            },
        )
        monkeypatch.setattr(
            manager,
            "_model_last_used",
            {
                "idle.gguf": now - 900,
                "busy.gguf": now - 900,
                "fresh.gguf": now - 10,
            },
        )
        monkeypatch.setenv("CURIE_MODEL_SUPERVISOR", "off")

        unloaded = manager.unload_idle_models(idle_seconds=600)
        assert unloaded == ["idle.gguf"]
        assert closed == ["idle.gguf"]
        assert list(cache) == ["busy.gguf", "fresh.gguf"]
    finally:
        busy_lock.release()


def test_ram_headroom_guard_skips_oversized_and_falls_back(monkeypatch, tmp_path):
    from llm import manager

    models_dir = tmp_path / "models"
    models_dir.mkdir()
    big = models_dir / "big.gguf"
    small = models_dir / "small.gguf"
    big.write_bytes(b"x")
    small.write_bytes(b"y")

    sizes = {
        "big.gguf": 20 * 1024 * 1024 * 1024,
        "small.gguf": 2 * 1024 * 1024 * 1024,
    }
    loaded_paths = []

    class FakeLlama:
        metadata: dict = {}

        def __init__(self, **kwargs):
            loaded_paths.append(kwargs["model_path"])
            self.kwargs = kwargs

        def close(self):
            pass

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(manager, "Llama", FakeLlama)
    monkeypatch.setattr(manager, "AVAILABLE_MODELS", ["big.gguf", "small.gguf"])
    monkeypatch.setattr(manager, "llama_models_cache", OrderedDict())
    monkeypatch.setattr(manager, "_model_file_bytes", lambda name: sizes.get(name, 0))
    # 10 GiB available RAM, 6 GiB safety floor -> big (20 GiB) skipped, small (2 GiB) loads
    monkeypatch.setattr(
        manager, "_available_ram_bytes", lambda: 10 * 1024 * 1024 * 1024
    )
    monkeypatch.setenv("LLM_MIN_FREE_RAM_MB", "6144")
    monkeypatch.setenv("CURIE_INFERENCE_WORKER", "0")
    monkeypatch.setenv("CURIE_MODEL_SUPERVISOR", "off")
    monkeypatch.setenv("LLM_GPU_LAYERS", "0")

    model, chosen = manager._load_model_with_fallback("big.gguf")
    assert chosen == "small.gguf"
    assert model is not None
    assert loaded_paths == ["models/small.gguf"]


def test_shared_worker_evicts_when_ram_headroom_low(monkeypatch):
    from llm import manager

    closed = []
    cache = OrderedDict(
        [
            (
                "resident.gguf",
                SimpleNamespace(
                    _curie_gpu_layers=0, close=lambda: closed.append("resident.gguf")
                ),
            )
        ]
    )
    ram_state = {"avail": 12 * 1024 * 1024 * 1024}

    def fake_avail():
        return ram_state["avail"]

    def fake_trim():
        if closed:
            ram_state["avail"] = 30 * 1024 * 1024 * 1024

    monkeypatch.setattr(manager, "llama_models_cache", cache)
    monkeypatch.setattr(manager, "MAX_MODELS_IN_CACHE", 4)
    monkeypatch.setattr(manager, "MAX_RESIDENT_MODEL_BYTES", 0)
    monkeypatch.setattr(manager, "_available_ram_bytes", fake_avail)
    monkeypatch.setattr(manager, "_trim_process_memory", fake_trim)
    monkeypatch.setattr(
        manager, "_model_file_bytes", lambda _name: 10 * 1024 * 1024 * 1024
    )
    monkeypatch.setenv("LLM_MIN_FREE_RAM_MB", "6144")
    monkeypatch.setenv("LLM_GPU_LAYERS", "0")
    monkeypatch.setenv("CURIE_MODEL_SUPERVISOR", "off")

    manager._evict_for_shared_worker("incoming.gguf")
    assert closed == ["resident.gguf"]
    assert list(cache) == []


def test_idle_npu_unloads_after_timeout(monkeypatch):
    from llm import accelerators

    terminated = []

    class FakeProc:
        def poll(self):
            return None

        def terminate(self):
            terminated.append(True)

        def wait(self, timeout=5):
            return 0

    monkeypatch.setattr(accelerators, "_flm_process", FakeProc())
    monkeypatch.setattr(accelerators, "_flm_last_used", time.monotonic() - 900)

    assert accelerators.unload_idle_npu(600) is True
    assert terminated == [True]
    assert accelerators._flm_process is None


def test_vision_defaults_to_cpu_and_unloads_when_idle(monkeypatch):
    from services import media_ingestion

    closed = []
    monkeypatch.setattr(
        media_ingestion,
        "_vision_model",
        SimpleNamespace(close=lambda: closed.append(True)),
    )
    monkeypatch.setattr(media_ingestion, "_vision_last_used", time.monotonic() - 600)

    assert media_ingestion.unload_idle_vision_model(300) is True
    assert closed == [True]
    assert media_ingestion._vision_model is None


def test_ecosystem_inference_forwards_hardware_stability_env(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to evaluate the PM2 ecosystem config")

    (tmp_path / ".env").write_text(
        "\n".join(
            (
                "LLM_KV_CACHE_TYPE=q8_0",
                "LLM_BATCH_SIZE=512",
                "LLM_UBATCH_SIZE=256",
                "LLM_IDLE_UNLOAD_SECONDS=600",
                "LLM_MIN_FREE_RAM_MB=6144",
                "CURIE_INFERENCE_NICE=5",
                "LLM_THREADS=8",
            )
        ),
        encoding="utf-8",
    )
    config = Path(__file__).parents[1] / "deploy" / "ecosystem.inference.config.cjs"
    script = (
        f"const config = require({json.dumps(str(config))});"
        "process.stdout.write(JSON.stringify(config.apps[0]));"
    )
    result = subprocess.run(
        [node, "-e", script],
        check=True,
        capture_output=True,
        text=True,
        env={"CURIE_ROOT": str(tmp_path)},
    )
    app = json.loads(result.stdout)
    assert app["max_memory_restart"] == "30G"
    env = app["env"]
    assert env["LLM_KV_CACHE_TYPE"] == "q8_0"
    assert env["LLM_BATCH_SIZE"] == "512"
    assert env["LLM_UBATCH_SIZE"] == "256"
    assert env["LLM_IDLE_UNLOAD_SECONDS"] == "600"
    assert env["LLM_MIN_FREE_RAM_MB"] == "6144"
    assert env["CURIE_INFERENCE_NICE"] == "5"
    assert env["OMP_NUM_THREADS"] == "8"
    assert env["TOKENIZERS_PARALLELISM"] == "false"
