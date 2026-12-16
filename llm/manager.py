# llm/manager.py

from __future__ import annotations

import os
import json
import logging
import hashlib
import time
import gc
import ctypes
import inspect
from collections import OrderedDict
from threading import Event, Lock, Thread
from dotenv import load_dotenv
from typing import TYPE_CHECKING

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from llama_cpp import Llama

try:
    import llama_cpp as _llama_cpp
    from llama_cpp import Llama
except ImportError:
    _llama_cpp = None  # type: ignore
    Llama = None  # type: ignore

# Load environment variables from .env unless explicitly disabled for isolated workers.
if os.getenv("PYTHON_DOTENV_DISABLED", "").strip().lower() not in {
    "1",
    "true",
    "yes",
    "on",
}:
    load_dotenv()

# Parse models from .env (comma-separated list)
models_env = os.getenv("LLM_MODELS", "")
AVAILABLE_MODELS = [m.strip() for m in models_env.split(",") if m.strip()]

# Fallback default if nothing set in .env
DEFAULT_LLAMA_MODEL = (
    AVAILABLE_MODELS[0]
    if AVAILABLE_MODELS
    else "Meta-Llama-3.1-8B-Instruct-Q4_K_M.gguf"
)

# Get config from environment variables
llm_config = {
    "provider": os.getenv("LLM_PROVIDER", "llama.cpp"),
    "model_path": os.getenv(
        "LLM_MODEL", ""
    ),  # Optional: not used if you use LLM_MODELS
    "temperature": float(os.getenv("LLM_TEMPERATURE", 0.7)),
}

# Cache for loaded llama models
llama_models_cache = OrderedDict()
_model_inference_locks: dict[str, Lock] = {}
_model_last_used: dict[str, float] = {}

# Dedicated CPU-only embedding engine slot (never evicts chat/GPU models)
_embedding_model = None
_embedding_model_name: str = ""
_embedding_last_used: float = 0.0
_embedding_lock = Lock()

# Response cache: {prompt_hash: (response, timestamp)}
# TTL: 300 seconds (5 minutes), max_size: 100 entries
_response_cache = OrderedDict()
_response_cache_ttl = 300
_response_cache_max_size = 100
_response_cache_lock = Lock()
_response_cache_hits = 0
_response_cache_misses = 0

# Memory management configuration
MAX_MODELS_IN_CACHE = max(1, int(os.getenv("LLM_MAX_LOADED_MODELS", "2")))
MAX_RESIDENT_MODEL_BYTES = max(0, int(os.getenv("LLM_MAX_RESIDENT_BYTES", "0")))
_last_gc_time = 0
_gc_interval = 300  # Run garbage collection every 5 minutes

# Background preload state
# _model_load_event is set once preload_llama_model() finishes (or is skipped/fails).
# ask_llm() waits on it so concurrent callers don't race to load the model.
_model_load_event = Event()
_model_lazy_lock = Lock()  # serialise concurrent lazy-load attempts in ask_llm()
_background_preload_started = False  # True only when start_background_preload() is used
# How long ask_llm() waits for a background preload to finish before giving up.
_PRELOAD_WAIT_TIMEOUT = 300  # seconds


def _trim_process_memory() -> None:
    """Run Python GC and return freed heap pages to the OS on glibc/Linux."""
    gc.collect()
    if os.name != "posix":
        return
    try:
        libc = ctypes.CDLL("libc.so.6")
        trim = getattr(libc, "malloc_trim", None)
        if trim is not None:
            trim(0)
    except Exception:
        pass


def _available_ram_bytes() -> int | None:
    """Return Linux MemAvailable in bytes, or None when unavailable."""
    try:
        with open("/proc/meminfo", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) * 1024
    except (OSError, ValueError):
        return None
    return None


def _min_free_ram_bytes() -> int:
    return max(0, _get_int_env("LLM_MIN_FREE_RAM_MB", 0)) * 1024 * 1024


def _estimated_model_ram_bytes(model_bytes: int) -> int:
    """Estimate resident RAM needed for weights plus KV/compute overhead."""
    if model_bytes <= 0:
        return 0
    return int(model_bytes * 1.15)


def _has_ram_headroom(model_bytes: int) -> bool:
    """Return False when loading *model_bytes* would breach LLM_MIN_FREE_RAM_MB."""
    min_free = _min_free_ram_bytes()
    if min_free <= 0 or model_bytes <= 0:
        return True
    avail = _available_ram_bytes()
    if avail is None:
        return True
    return (avail - _estimated_model_ram_bytes(model_bytes)) >= min_free


def _close_cached_model(model_name: str, model: object) -> None:
    _model_last_used.pop(model_name, None)
    lock = _model_inference_locks.pop(model_name, None)

    def _release() -> None:
        if hasattr(model, "set_cache"):
            try:
                model.set_cache(None)
            except Exception:
                pass
        if hasattr(model, "close"):
            model.close()

    if lock is not None:
        with lock:
            _release()
    else:
        _release()


def unload_idle_models(idle_seconds: float | None = None) -> list[str]:
    """Unload cached models that have been idle longer than *idle_seconds*.

    Never blocks or interrupts a model currently executing inference.
    """
    if idle_seconds is None:
        try:
            idle_seconds = float(os.getenv("LLM_IDLE_UNLOAD_SECONDS", "0"))
        except (TypeError, ValueError):
            idle_seconds = 0.0
    if idle_seconds <= 0:
        return []

    unloaded: list[str] = []
    now = time.monotonic()
    if not _model_lazy_lock.acquire(blocking=False):
        return []
    try:
        for name in list(llama_models_cache):
            last_used = _model_last_used.get(name)
            if last_used is None:
                _model_last_used[name] = now
                continue
            if now - last_used < idle_seconds:
                continue
            inf_lock = _model_inference_locks.get(name)
            acquired = False
            if inf_lock is not None:
                acquired = inf_lock.acquire(blocking=False)
                if not acquired:
                    continue
            try:
                model = llama_models_cache.pop(name, None)
                _model_last_used.pop(name, None)
                _model_inference_locks.pop(name, None)
                if model is not None and hasattr(model, "close"):
                    model.close()
                try:
                    from services.runtime_kernel import model_supervisor

                    supervisor = model_supervisor()
                    if supervisor is not None:
                        supervisor.remove(name, False)
                except Exception:
                    pass
                unloaded.append(name)
            finally:
                if acquired and inf_lock is not None:
                    inf_lock.release()
    finally:
        _model_lazy_lock.release()

    if unloaded:
        _trim_process_memory()
        logger.info("Unloaded idle LLM model(s): %s", ", ".join(unloaded))

    # Also unload the dedicated CPU embedding model after idle timeout.
    global _embedding_model, _embedding_model_name, _embedding_last_used
    if _embedding_model is not None and _embedding_lock.acquire(blocking=False):
        try:
            if (
                _embedding_model is not None
                and _embedding_last_used > 0.0
                and (now - _embedding_last_used) >= idle_seconds
            ):
                if hasattr(_embedding_model, "close"):
                    _embedding_model.close()
                unloaded.append(_embedding_model_name or "embedding_model")
                _embedding_model = None
                _embedding_model_name = ""
                _embedding_last_used = 0.0
        finally:
            _embedding_lock.release()
    return unloaded


def active_embedding_model_name() -> str:
    """Return configured or loaded local GGUF embedding model filename."""
    if _embedding_model_name:
        return _embedding_model_name
    configured = (
        os.getenv("LLM_EMBEDDING_MODEL", "").strip()
        or os.getenv("CURIE_EMBEDDING_MODEL", "").strip()
    )
    if configured and configured.endswith(".gguf"):
        return configured
    default_name = "embeddinggemma-300M-Q8_0.gguf"
    if os.path.exists(os.path.join("models", default_name)):
        return default_name
    try:
        for fname in sorted(os.listdir("models")):
            if fname.endswith(".gguf") and "embed" in fname.casefold():
                return fname
    except OSError:
        pass
    return default_name


def _ensure_embedding_model():
    """Lazily load the dedicated CPU-only GGUF embedding model (zero GPU VRAM)."""
    global _embedding_model, _embedding_model_name, _embedding_last_used
    if _embedding_model is not None:
        return _embedding_model
    if Llama is None:
        return None
    model_name = active_embedding_model_name()
    if not model_name or os.path.basename(model_name) != model_name:
        return None
    model_path = os.path.join("models", model_name)
    if not os.path.isfile(model_path):
        return None
    n_ctx = max(512, min(4096, _get_int_env("LLM_EMBEDDING_CTX", 1024)))
    n_threads = max(2, min(8, _get_int_env("LLM_EMBEDDING_THREADS", 4)))
    try:
        kwargs = {
            "model_path": model_path,
            "n_ctx": n_ctx,
            "n_batch": 512,
            "n_threads": n_threads,
            "n_threads_batch": n_threads,
            "n_gpu_layers": 0,  # Strict CPU AVX-512 — zero Radeon 890M GPU contention
            "embedding": True,
            "use_mmap": True,
            "verbose": logger.isEnabledFor(logging.DEBUG),
        }
        model = Llama(**_filter_llama_kwargs(kwargs))
        _embedding_model = model
        _embedding_model_name = model_name
        _embedding_last_used = time.monotonic()
        logger.info(
            "Loaded CPU-only embedding engine %s (ctx=%d, threads=%d, gpu_layers=0)",
            model_name,
            n_ctx,
            n_threads,
        )
        return model
    except Exception as exc:
        logger.warning("Failed to load local embedding model %s: %s", model_name, exc)
        return None


def embed_text_local(text: str) -> list[float] | None:
    """Compute a unit-normalized dense embedding on CPU inside curie-inference."""
    global _embedding_last_used
    clean = " ".join(str(text or "").split())[:2000]
    if not clean:
        return None
    with _embedding_lock:
        model = _ensure_embedding_model()
        if model is None:
            return None
        try:
            _embedding_last_used = time.monotonic()
            if hasattr(model, "create_embedding"):
                resp = model.create_embedding(clean)
                data = resp.get("data") if isinstance(resp, dict) else None
                raw_vec = (
                    data[0].get("embedding")
                    if isinstance(data, list) and data and isinstance(data[0], dict)
                    else None
                )
            elif hasattr(model, "embed"):
                raw_vec = model.embed(clean)
            else:
                return None
            if not raw_vec or not isinstance(raw_vec, list):
                return None
            # Some pooling modes return list-of-vectors per token; mean-pool safely.
            if isinstance(raw_vec[0], list):
                dims = len(raw_vec[0])
                count = len(raw_vec)
                vec = [
                    sum(float(tok[i]) for tok in raw_vec) / count for i in range(dims)
                ]
            else:
                vec = [float(v) for v in raw_vec]
            norm = sum(v * v for v in vec) ** 0.5
            if norm <= 0.0:
                return None
            return [v / norm for v in vec]
        except Exception as exc:
            logger.debug("Local CPU embedding computation failed: %s", exc)
            return None


def memory_status() -> dict:
    """Return non-sensitive memory and tuning telemetry for diagnostics."""
    avail = _available_ram_bytes()
    try:
        idle_secs = float(os.getenv("LLM_IDLE_UNLOAD_SECONDS", "0"))
    except (TypeError, ValueError):
        idle_secs = 0.0
    n_batch, n_ubatch = _model_batch_sizes()
    return {
        "resident_model_bytes": _resident_model_bytes(),
        "max_resident_model_bytes": MAX_RESIDENT_MODEL_BYTES,
        "mem_available_mb": (
            round(avail / (1024 * 1024), 1) if avail is not None else None
        ),
        "min_free_ram_mb": max(0, _get_int_env("LLM_MIN_FREE_RAM_MB", 0)),
        "idle_unload_seconds": idle_secs,
        "kv_cache_type": os.getenv("LLM_KV_CACHE_TYPE", "auto").strip().casefold(),
        "prefix_cache_mb": max(0, _get_int_env("LLM_PREFIX_CACHE_MB", 0)),
        "embedding_model": active_embedding_model_name(),
        "embedding_loaded": _embedding_model is not None,
        "batch_size": n_batch,
        "ubatch_size": n_ubatch,
    }


def reset_runtime_state(*, unload_models: bool = False) -> None:
    """Reset mutable inference state for tests and controlled lifecycle restarts."""
    global _response_cache_hits, _response_cache_misses, _last_gc_time
    with _response_cache_lock:
        _response_cache.clear()
        _response_cache_hits = 0
        _response_cache_misses = 0
    if unload_models:
        global _embedding_model, _embedding_model_name, _embedding_last_used
        with _model_lazy_lock:
            while llama_models_cache:
                name, model = llama_models_cache.popitem(last=False)
                _close_cached_model(name, model)
            _model_inference_locks.clear()
            _model_last_used.clear()
        with _embedding_lock:
            if _embedding_model is not None and hasattr(_embedding_model, "close"):
                _embedding_model.close()
            _embedding_model = None
            _embedding_model_name = ""
            _embedding_last_used = 0.0
        _trim_process_memory()
    else:
        _model_inference_locks.clear()
        _model_last_used.clear()
    _last_gc_time = 0


def _trigger_garbage_collection():
    """Periodically trigger garbage collection to free memory."""
    global _last_gc_time
    current_time = time.time()
    if current_time - _last_gc_time > _gc_interval:
        gc.collect()
        _last_gc_time = current_time
        logger.debug("Triggered garbage collection")


def _cleanup_excess_models():
    """
    Keep only the most recently used models in cache.
    Prevents unbounded memory growth from loading multiple models.
    """
    global llama_models_cache
    if len(llama_models_cache) > MAX_MODELS_IN_CACHE:
        while len(llama_models_cache) > MAX_MODELS_IN_CACHE:
            model_name, model = llama_models_cache.popitem(last=False)
            _close_cached_model(model_name, model)
            try:
                from services.runtime_kernel import model_supervisor

                supervisor = model_supervisor()
                if supervisor is not None:
                    supervisor.remove(model_name, False)
            except Exception:
                pass
            logger.info(f"Unloading excess model from cache: {model_name}")
        gc.collect()
        _trigger_garbage_collection()


def _model_file_bytes(model_name: str) -> int:
    try:
        return os.path.getsize(os.path.join("models", model_name))
    except OSError:
        return 0


def _resident_model_bytes() -> int:
    return sum(_model_file_bytes(name) for name in llama_models_cache)


def _evict_for_shared_worker(preferred_model):
    """Bound GPU residency, model count, aggregate bytes, and free-RAM floor."""
    from llm.accelerators import select_llama_gpu_layers

    wants_gpu = select_llama_gpu_layers(preferred_model) != 0
    preferred_bytes = _model_file_bytes(preferred_model)
    evicted_any = False
    while llama_models_cache:
        gpu_names = [
            name
            for name, model in llama_models_cache.items()
            if getattr(model, "_curie_gpu_layers", 0) != 0
        ]
        exceeds_byte_budget = bool(
            MAX_RESIDENT_MODEL_BYTES
            and preferred_bytes
            and _resident_model_bytes() + preferred_bytes > MAX_RESIDENT_MODEL_BYTES
        )
        needs_ram_headroom = bool(
            preferred_bytes and not _has_ram_headroom(preferred_bytes)
        )
        if wants_gpu and gpu_names:
            old_name = gpu_names[0]
        elif (
            len(llama_models_cache) >= MAX_MODELS_IN_CACHE
            or exceeds_byte_budget
            or needs_ram_headroom
        ):
            old_name = next(iter(llama_models_cache))
        else:
            break
        old_model = llama_models_cache.pop(old_name)
        _close_cached_model(old_name, old_model)
        evicted_any = True
        from services.runtime_kernel import model_supervisor

        supervisor = model_supervisor()
        if supervisor is not None:
            supervisor.remove(old_name, False)
        logger.info(
            "Evicted %s before loading %s (models=%d, checkpoint_bytes=%d, limit=%d)",
            old_name,
            preferred_model,
            len(llama_models_cache),
            _resident_model_bytes(),
            MAX_RESIDENT_MODEL_BYTES,
        )
        if needs_ram_headroom:
            _trim_process_memory()
    if evicted_any:
        _trim_process_memory()
    else:
        gc.collect()


class ResponseCache:
    """Simple TTL-based cache for LLM responses."""

    @staticmethod
    def _make_key(
        prompt: str,
        temperature: float,
        max_tokens: int,
        model_name: str = "",
        owner_scope: str = "public",
    ) -> str:
        """Create a hash key from prompt + parameters."""
        import json
        from llm.chat_prompt import as_chat_prompt

        structured = as_chat_prompt(prompt)
        key_str = json.dumps(
            [
                owner_scope,
                model_name,
                structured.messages,
                structured.evidence,
                structured.json_output,
                structured.json_schema,
                structured.tools,
                structured.tool_choice,
                temperature,
                max_tokens,
            ],
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha256(key_str.encode()).hexdigest()

    @staticmethod
    def get(
        prompt: str,
        temperature: float,
        max_tokens: int,
        model_name: str = "",
        owner_scope: str = "public",
    ) -> str | None:
        """Get cached response if available and not expired."""
        global _response_cache_hits, _response_cache_misses

        key = ResponseCache._make_key(
            prompt, temperature, max_tokens, model_name, owner_scope
        )
        with _response_cache_lock:
            if key in _response_cache:
                response, timestamp = _response_cache[key]
                if time.monotonic() - timestamp < _response_cache_ttl:
                    _response_cache_hits += 1
                    logger.debug(f"Response cache hit (key={key[:8]}...)")
                    return response
                else:
                    # Expired, remove it
                    del _response_cache[key]
            _response_cache_misses += 1
        return None

    @staticmethod
    def set(
        prompt: str,
        temperature: float,
        max_tokens: int,
        response: str,
        model_name: str = "",
        owner_scope: str = "public",
    ):
        """Cache a response."""
        key = ResponseCache._make_key(
            prompt, temperature, max_tokens, model_name, owner_scope
        )
        with _response_cache_lock:
            _response_cache[key] = (response, time.monotonic())
            # FIFO eviction when exceeding max size
            while len(_response_cache) > _response_cache_max_size:
                _response_cache.popitem(last=False)

    @staticmethod
    def stats() -> dict:
        """Return cache statistics."""
        with _response_cache_lock:
            hits = _response_cache_hits
            misses = _response_cache_misses
            size = len(_response_cache)
        total = hits + misses
        hit_rate = (hits / total * 100) if total > 0 else 0
        return {
            "hits": hits,
            "misses": misses,
            "hit_rate_percent": round(hit_rate, 1),
            "size": size,
            "name": "model_responses",
            "owner_scope": "user for conversation; public only for explicitly shared calls",
            "ttl_seconds": _response_cache_ttl,
            "max_size": _response_cache_max_size,
            "invalidation_event": "TTL expiry, model change, or runtime reset",
            "sensitivity": "personal",
        }


def _select_available_model(preferred: str | None = None) -> str | None:
    candidates = []
    if preferred:
        candidates.append(preferred)
    candidates.extend(AVAILABLE_MODELS)

    seen = set()
    for model_name in candidates:
        if not model_name or model_name in seen:
            continue
        seen.add(model_name)
        model_path = os.path.join("models", model_name)
        if os.path.exists(model_path):
            return model_name
    return None


def _load_model_with_fallback(
    preferred: str | None = None,
) -> tuple[Llama | None, str | None]:
    """
    Attempts to load a model, trying fallbacks if the preferred model fails.
    Returns (loaded_model, model_name) or (None, None) if all models fail.
    """
    if Llama is None:
        logger.error("llama_cpp is not installed")
        return None, None

    # Build candidate list
    candidates = []
    if preferred:
        candidates.append(preferred)
    if os.getenv("CURIE_INFERENCE_WORKER") != "1":
        candidates.extend(AVAILABLE_MODELS)

    # Try each candidate in order
    seen = set()
    # Select CPU, GPU, or CPU+iGPU automatically. The selected llama.cpp build
    # still verifies backend compatibility while loading and falls back below.
    from llm.accelerators import select_llama_gpu_layers

    # Suppress llama.cpp's own verbose init output unless DEBUG logging is on.
    verbose = logger.isEnabledFor(logging.DEBUG)

    for model_name in candidates:
        if not model_name or model_name in seen:
            continue
        seen.add(model_name)

        model_path = os.path.join("models", model_name)
        if not os.path.exists(model_path):
            logger.warning(f"Model file not found: {model_path}")
            continue

        model_bytes = _model_file_bytes(model_name)
        if model_bytes and not _has_ram_headroom(model_bytes):
            while llama_models_cache and not _has_ram_headroom(model_bytes):
                evicted_name, evicted_model = llama_models_cache.popitem(last=False)
                _close_cached_model(evicted_name, evicted_model)
                _trim_process_memory()
                logger.info(
                    "Evicted %s to reclaim RAM headroom before loading %s",
                    evicted_name,
                    model_name,
                )
            if not _has_ram_headroom(model_bytes):
                avail = _available_ram_bytes()
                logger.warning(
                    "Skipping %s: insufficient available RAM (%s MiB free, need ~%d MiB + %d MiB headroom)",
                    model_name,
                    round(avail / (1024 * 1024), 1) if avail is not None else "unknown",
                    round(_estimated_model_ram_bytes(model_bytes) / (1024 * 1024)),
                    round(_min_free_ram_bytes() / (1024 * 1024)),
                )
                continue

        n_gpu_layers = select_llama_gpu_layers(model_name)
        n_threads = _model_threads(model_name)
        n_batch, n_ubatch = _model_batch_sizes()
        use_mmap = os.getenv("LLM_USE_MMAP", "true").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        use_mlock = os.getenv("LLM_USE_MLOCK", "false").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }

        supervisor = None
        try:
            from services.runtime_kernel import model_supervisor

            supervisor = model_supervisor()
            if supervisor is not None:
                decision = __import__("json").loads(
                    supervisor.request_load(
                        model_name,
                        os.path.getsize(model_path),
                        int(time.time() * 1000),
                    )
                )
                if not decision.get("admitted"):
                    logger.warning(
                        "Model supervisor deferred %s: %s",
                        model_name,
                        decision.get("reason", "capacity"),
                    )
                    continue
                for evicted in decision.get("evict", []):
                    evicted_model = llama_models_cache.pop(str(evicted), None)
                    if evicted_model is not None:
                        _close_cached_model(str(evicted), evicted_model)
                    else:
                        _model_inference_locks.pop(str(evicted), None)
        except RuntimeError:
            raise
        except Exception as exc:
            logger.warning("Model supervisor admission failed: %s", exc)
        layer_attempts = [n_gpu_layers]
        if n_gpu_layers != 0:
            layer_attempts.append(0)
        for layers in layer_attempts:
            backend = "GPU/hybrid" if layers != 0 else "CPU"
            flash_attn = _flash_attention_enabled(layers)
            kv_kwargs = _kv_cache_kwargs(flash_attn)
            logger.info("Attempting to load model %s using %s", model_name, backend)
            try:
                llama_kwargs = {
                    "model_path": model_path,
                    "n_ctx": MODEL_CONTEXT_SIZE,
                    "n_batch": n_batch,
                    "n_ubatch": n_ubatch,
                    "n_threads": n_threads,
                    "n_threads_batch": n_threads,
                    "n_gpu_layers": layers,
                    "flash_attn": flash_attn,
                    "offload_kqv": True,
                    "op_offload": True,
                    "use_mmap": use_mmap,
                    "use_mlock": use_mlock,
                    "verbose": verbose,
                    **kv_kwargs,
                }
                model = Llama(**_filter_llama_kwargs(llama_kwargs))
                _configure_thinking_template(model)
                _configure_prefix_cache(model, model_name)
                model._curie_gpu_layers = layers
                _model_last_used[model_name] = time.monotonic()
                logger.info(
                    "Successfully loaded model %s using %s (ctx=%d, threads=%d, batch=%d/%d, kv=%s)",
                    model_name,
                    backend,
                    MODEL_CONTEXT_SIZE,
                    n_threads,
                    n_batch,
                    n_ubatch,
                    "q8_0" if kv_kwargs else "f16",
                )
                if supervisor is not None:
                    supervisor.loaded(
                        model_name,
                        os.path.getsize(model_path),
                        int(time.time() * 1000),
                    )
                try:
                    from llm.inference_service import get_inference_service

                    get_inference_service().note_model_reload()
                except Exception:
                    pass
                return model, model_name
            except Exception as e:
                logger.error("Failed to load %s using %s: %s", model_name, backend, e)
        if supervisor is not None:
            supervisor.load_failed(model_name)
        continue

    logger.error("All model loading attempts failed")
    return None, None


# Context window and token management configuration from environment variables
# Helper function to safely parse integer environment variables
def _get_int_env(key, default):
    try:
        return int(os.getenv(key, default))
    except (ValueError, TypeError):
        logger.warning(
            f"Invalid value '{os.getenv(key)}' for {key}, using default {default}"
        )
        return default


def _model_threads(model_name: str) -> int:
    """Return a measured per-model CPU thread count with a safe global fallback."""

    fallback = max(1, _get_int_env("LLM_THREADS", os.cpu_count() or 4))
    try:
        overrides = json.loads(os.getenv("LLM_THREADS_BY_MODEL", "{}"))
        value = overrides.get(model_name) if isinstance(overrides, dict) else None
        if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 256:
            return value
    except (json.JSONDecodeError, TypeError):
        logger.warning("Invalid LLM_THREADS_BY_MODEL configuration; using default")
    return fallback


def _flash_attention_enabled(gpu_layers: int) -> bool:
    """Enable measured GPU Flash Attention while keeping CPU models conservative."""

    configured = os.getenv("LLM_FLASH_ATTENTION", "auto").strip().casefold()
    if configured in {"1", "true", "yes", "on"}:
        return True
    if configured in {"0", "false", "no", "off"}:
        return False
    return gpu_layers != 0


def _model_batch_sizes() -> tuple[int, int]:
    """Return bounded prompt batch and micro-batch sizes to prevent prefill stalls."""
    n_batch = max(32, min(4096, _get_int_env("LLM_BATCH_SIZE", 512)))
    n_ubatch = max(32, min(n_batch, _get_int_env("LLM_UBATCH_SIZE", 256)))
    return n_batch, n_ubatch


def _kv_cache_kwargs(flash_attn: bool) -> dict[str, int]:
    """Return quantized KV-cache kwargs when enabled and supported by llama.cpp.

    Quantizing the K/V cache to Q8_0 cuts KV RAM in half with negligible
    quality impact. In llama.cpp, quantized V cache requires flash attention;
    without flash attention we only quantize K (or keep F16 in auto mode).
    """
    configured = os.getenv("LLM_KV_CACHE_TYPE", "auto").strip().casefold()
    if configured in {"", "off", "none", "f16", "fp16"}:
        return {}
    if _llama_cpp is None:
        return {}
    if configured == "auto":
        if not flash_attn:
            return {}
        q8 = getattr(_llama_cpp, "GGML_TYPE_Q8_0", None)
        return {"type_k": q8, "type_v": q8} if isinstance(q8, int) else {}
    if configured in {"q8", "q8_0"}:
        q8 = getattr(_llama_cpp, "GGML_TYPE_Q8_0", None)
        if not isinstance(q8, int):
            return {}
        return {"type_k": q8, "type_v": q8} if flash_attn else {"type_k": q8}
    if configured in {"q4", "q4_0"}:
        q4 = getattr(_llama_cpp, "GGML_TYPE_Q4_0", None)
        if not isinstance(q4, int):
            return {}
        return {"type_k": q4, "type_v": q4} if flash_attn else {"type_k": q4}
    logger.warning("Unknown LLM_KV_CACHE_TYPE=%r; using default F16", configured)
    return {}


def _filter_llama_kwargs(kwargs: dict) -> dict:
    """Drop kwargs unsupported by the active Llama constructor (or test double)."""
    if Llama is None:
        return kwargs
    try:
        sig = inspect.signature(Llama)
    except (TypeError, ValueError):
        return kwargs
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return kwargs
    return {k: v for k, v in kwargs.items() if k in sig.parameters}


MODEL_CONTEXT_SIZE = _get_int_env(
    "LLM_CONTEXT_SIZE", 2048
)  # Total context window size for llama.cpp models
CONTEXT_BUFFER_TOKENS = _get_int_env(
    "LLM_CONTEXT_BUFFER", 16
)  # Reserve buffer for system tokens, etc.
MIN_AVAILABLE_TOKENS = _get_int_env(
    "LLM_MIN_TOKENS", 64
)  # Minimum tokens required for a meaningful response
FALLBACK_MAX_TOKENS = _get_int_env(
    "LLM_FALLBACK_MAX_TOKENS", 512
)  # Conservative fallback if tokenization fails
DEFAULT_MAX_TOKENS = _get_int_env(
    "LLM_DEFAULT_MAX_TOKENS", 256
)  # Default max_tokens for ask_llm() when the caller does not specify a value (default: 256)


def preload_llama_model():
    """
    Loads the default Llama model into memory at startup.
    Should be called ONCE before any ask_llm calls.
    Skipped automatically when no llama.cpp provider is configured.

    Always sets ``_model_load_event`` on return (whether the model was loaded,
    skipped, or the load failed) so that any ``ask_llm()`` callers waiting on
    the event are unblocked.
    """
    if (
        os.getenv("CURIE_INFERENCE_SOCKET")
        and os.getenv("CURIE_INFERENCE_WORKER") != "1"
    ):
        _model_load_event.set()
        return
    # Honour LLM_PROVIDER_PRIORITY to skip local GGUF loading for cloud-only
    # configurations.  LLM_PROVIDER is treated as a legacy override, but we
    # normalise it to lowercase and only fall back to "llama.cpp" when both
    # LLM_PROVIDER and LLM_PROVIDER_PRIORITY are absent.
    provider_priority = [
        p.strip().lower()
        for p in os.getenv("LLM_PROVIDER_PRIORITY", "").split(",")
        if p.strip()
    ]
    provider = llm_config.get("provider", "").strip().lower()
    # If neither source mentions llama.cpp, skip the local preload.
    if provider_priority:
        # Provider priority is explicitly configured — respect it.
        if "llama.cpp" not in provider_priority:
            logger.info("Skipping llama.cpp model preload (cloud-only provider config)")
            _model_load_event.set()
            return
    elif provider and provider != "llama.cpp":
        # No priority list, but LLM_PROVIDER is set to a non-local value.
        logger.info("Skipping llama.cpp model preload (cloud-only provider config)")
        _model_load_event.set()
        return
    # Else: neither is set (defaults), fall through and load the local model.

    if Llama is None:
        _model_load_event.set()
        raise RuntimeError("llama_cpp is not installed")

    preferred_model = llm_config.get("model_path") or DEFAULT_LLAMA_MODEL
    logger.info(f"Preloading LLM model (preferred: {preferred_model})")

    model, model_name = _load_model_with_fallback(preferred_model)
    if model is None or model_name is None:
        _model_load_event.set()
        raise RuntimeError("Failed to load any available LLM model")

    llama_models_cache[model_name] = model
    logger.info(f"Preloaded model: {model_name}")
    _model_load_event.set()


def _run_preload_background():
    """Worker target for :func:`start_background_preload`."""
    try:
        preload_llama_model()
    except Exception as exc:
        logger.warning("Background LLM preload failed: %s", exc, exc_info=True)
    finally:
        # Always signal — even on failure — so ask_llm() is never blocked forever.
        _model_load_event.set()


def start_background_preload() -> Thread:
    """Load the LLM model in a background daemon thread.

    Returns immediately so that connectors and the workflow can start while
    the model warms up.  The first :func:`ask_llm` call that needs the local
    model will wait (up to 5 minutes) for the preload to finish.

    Returns
    -------
    threading.Thread
        The daemon thread handling the preload (joinable if needed).
    """
    global _background_preload_started
    _background_preload_started = True
    t = Thread(target=_run_preload_background, daemon=True, name="llm-preload")
    t.start()
    logger.info("LLM model preload started in background thread")
    return t


def _configure_prefix_cache(model, model_name: str = "") -> bool:
    """Attach a bounded llama.cpp RAM prefix cache when LLM_PREFIX_CACHE_MB > 0."""
    cache_mb = max(0, _get_int_env("LLM_PREFIX_CACHE_MB", 0))
    if cache_mb <= 0 or _llama_cpp is None:
        return False
    ram_cache_cls = getattr(_llama_cpp, "LlamaRAMCache", None)
    set_cache = getattr(model, "set_cache", None)
    if ram_cache_cls is None or not callable(set_cache):
        return False
    try:
        # Cap at 4096 MiB so prefix cache can never starve model weights or OS RAM.
        bounded_mb = min(cache_mb, 4096)
        set_cache(ram_cache_cls(capacity_bytes=bounded_mb * 1024 * 1024))
        logger.info(
            "Enabled bounded LlamaRAMCache (%d MiB) for %s",
            bounded_mb,
            model_name or "model",
        )
        return True
    except Exception as exc:
        logger.warning(
            "Failed to attach LlamaRAMCache for %s: %s",
            model_name or "model",
            exc,
        )
        return False


def _normalize_native_tool_calls(message: dict) -> str | None:
    """Normalize OpenAI tool_calls or Qwen/Hermes <tool_call> tags to JSON calls."""
    if not isinstance(message, dict):
        return None
    calls: list[dict] = []
    raw_tool_calls = message.get("tool_calls")
    if isinstance(raw_tool_calls, list):
        for item in raw_tool_calls:
            if not isinstance(item, dict):
                continue
            fn = item.get("function") if isinstance(item.get("function"), dict) else {}
            name = str(fn.get("name") or item.get("name") or "").strip()
            if not name:
                continue
            raw_args = fn.get("arguments", {})
            if isinstance(raw_args, str):
                try:
                    parsed = json.loads(raw_args) if raw_args.strip() else {}
                    args = parsed if isinstance(parsed, dict) else {}
                except json.JSONDecodeError:
                    args = {}
            elif isinstance(raw_args, dict):
                args = dict(raw_args)
            else:
                args = {}
            calls.append({"tool": name, "arguments": args})
    if calls:
        return json.dumps({"action": "tools", "calls": calls}, ensure_ascii=False)

    content = str(message.get("content") or "")
    if "<tool_call>" not in content:
        return None
    # Strip hidden thinking blocks before extracting <tool_call> payloads.
    cleaned = re.sub(r"<think>.*?</think>", "", content, flags=re.I | re.S)
    for block in re.findall(
        r"<tool_call>(.*?)</tool_call>", cleaned, flags=re.I | re.S
    ):
        inner = block.strip()
        if not inner:
            continue
        if inner.startswith("{"):
            try:
                parsed = json.loads(inner)
                if isinstance(parsed, dict):
                    name = str(parsed.get("name") or parsed.get("tool") or "").strip()
                    raw_args = parsed.get("arguments")
                    if raw_args is None:
                        raw_args = parsed.get("args")
                    if isinstance(raw_args, str):
                        try:
                            raw_args = json.loads(raw_args)
                        except json.JSONDecodeError:
                            raw_args = {}
                    args = raw_args if isinstance(raw_args, dict) else {}
                    if name:
                        calls.append({"tool": name, "arguments": args})
                        continue
            except json.JSONDecodeError:
                pass
        fn_match = re.search(
            r"<function=([^>\s]+)\s*>(.*?)</function>", inner, flags=re.I | re.S
        )
        if fn_match:
            name = fn_match.group(1).strip()
            body = fn_match.group(2)
            args = {}
            for param_name, param_val in re.findall(
                r"<parameter=([^>\s]+)\s*>(.*?)</parameter>",
                body,
                flags=re.I | re.S,
            ):
                val_str = param_val.strip()
                try:
                    args[param_name.strip()] = json.loads(val_str)
                except (json.JSONDecodeError, ValueError):
                    args[param_name.strip()] = val_str
            if name:
                calls.append({"tool": name, "arguments": args})
    if calls:
        return json.dumps({"action": "tools", "calls": calls}, ensure_ascii=False)
    return None


_THINKING_ROLES = frozenset({"reasoning", "deep_reasoning"})


def _thinking_mode() -> str:
    """Resolve thinking mode: 'off', 'selective' (reasoning roles), or 'on'."""
    raw = os.getenv("LLM_THINKING_MODE", "").strip().lower()
    if raw in {"off", "selective", "on"}:
        return raw
    disabled = os.getenv("LLM_DISABLE_THINKING", "true").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    return "off" if disabled else "on"


def _thinking_budget_tokens() -> int:
    """Maximum hidden-thinking tokens before forcing </think> (0 = unbounded)."""
    return max(0, min(_get_int_env("LLM_THINKING_BUDGET_TOKENS", 512), 4096))


def _should_enable_thinking_for_turn(role: str | None, prompt) -> bool:
    """Decide per-turn whether hidden thinking should be enabled."""
    if getattr(prompt, "json_output", False) or getattr(prompt, "tools", None):
        return False
    mode = _thinking_mode()
    if mode == "off":
        return False
    if mode == "on":
        return True
    return str(role or "").strip().lower() in _THINKING_ROLES


def _resolve_think_close_token_id(model) -> int | None:
    """Return the single special token ID for </think> when supported by the model."""
    tokenize = getattr(model, "tokenize", None)
    if not callable(tokenize):
        return None
    for candidate in (b"</think>", b"</thinking>"):
        try:
            tokens = tokenize(candidate, add_bos=False, special=True)
        except TypeError:
            try:
                tokens = tokenize(candidate)
            except Exception:
                continue
        except Exception:
            continue
        if (
            isinstance(tokens, list)
            and len(tokens) == 1
            and isinstance(tokens[0], int)
            and not isinstance(tokens[0], bool)
        ):
            return tokens[0]
    return None


def _make_thinking_budget_processor(close_token_id: int | None, budget_tokens: int):
    """Build an O(1)-per-step LogitsProcessor that forces </think> at budget_tokens."""
    if close_token_id is None or budget_tokens <= 0:
        return None
    state: dict[str, int | bool | None] = {"prompt_len": None, "closed": False}

    def _processor(input_ids, scores):
        if state["closed"]:
            return scores
        if state["prompt_len"] is None:
            state["prompt_len"] = len(input_ids)
        generated_len = len(input_ids) - int(state["prompt_len"])
        if generated_len > 0 and int(input_ids[-1]) == close_token_id:
            state["closed"] = True
            return scores
        if generated_len >= budget_tokens and 0 <= close_token_id < len(scores):
            scores[:] = -1e9
            scores[close_token_id] = 100.0
            state["closed"] = True
        return scores

    return _processor


def _configure_thinking_template(model):
    """Pre-build both thinking and non-thinking Jinja chat handlers (zero-reload toggle)."""
    template = model.metadata.get("tokenizer.chat_template", "")
    if "enable_thinking" not in template:
        return
    from llama_cpp.llama_chat_format import Jinja2ChatFormatter

    eos, bos = model.token_eos(), model.token_bos()
    eos_str = model.detokenize([eos], special=True).decode("utf-8") if eos >= 0 else ""
    bos_str = model.detokenize([bos], special=True).decode("utf-8") if bos >= 0 else ""
    stop_ids = [eos] if eos >= 0 else []

    nothink_handler = Jinja2ChatFormatter(
        template="{% set enable_thinking = false %}" + template,
        eos_token=eos_str,
        bos_token=bos_str,
        stop_token_ids=stop_ids,
    ).to_chat_handler()
    think_handler = Jinja2ChatFormatter(
        template="{% set enable_thinking = true %}" + template,
        eos_token=eos_str,
        bos_token=bos_str,
        stop_token_ids=stop_ids,
    ).to_chat_handler()

    model._curie_chat_handler_nothink = nothink_handler
    model._curie_chat_handler_think = think_handler
    model._curie_think_close_token_id = _resolve_think_close_token_id(model)

    mode = _thinking_mode()
    model.chat_handler = think_handler if mode == "on" else nothink_handler


def _apply_generation_controls(
    prompt: str, model_name: str = "", role: str | None = None
) -> str:
    """Apply model controls that keep private reasoning out of responses."""
    # /no_think is a Qwen-specific switch. Other families use their native
    # chat templates and output-channel handling instead.
    if model_name and "qwen" not in model_name.lower():
        return prompt
    # The 2507 Instruct checkpoint is natively non-thinking; adding the Qwen3
    # control phrase would become ordinary user text rather than a control.
    if "instruct-2507" in model_name.lower():
        return prompt
    if (
        re.search(r"qwen3[._-][568]", model_name, re.I)
        or "saluki" in model_name.lower()
    ):
        # These checkpoints use enable_thinking in their Jinja template.
        return prompt
    thinking_mode = _thinking_mode()
    if thinking_mode == "on":
        disable_thinking = False
    elif thinking_mode == "off":
        disable_thinking = True
    elif thinking_mode == "selective":
        disable_thinking = not _should_enable_thinking_for_turn(role, prompt)
    else:
        disable_thinking = os.getenv("LLM_DISABLE_THINKING", "true").lower() in (
            "1",
            "true",
            "yes",
        )
    if disable_thinking and "/no_think" not in prompt:
        from llm.chat_prompt import ChatPrompt

        if isinstance(prompt, ChatPrompt):
            return prompt.with_system_guidance("/no_think")
        stripped = prompt.rstrip()
        # The control belongs to the user/instruction context, before the
        # assistant generation marker. Appending it after ``Assistant:`` makes
        # it look like assistant output and can cause an immediate empty stop.
        if stripped.endswith("Assistant:"):
            return f"{stripped[:-len('Assistant:')].rstrip()}\n/no_think\nAssistant:"
        return f"{stripped}\n/no_think"
    return prompt


def _prompt_to_chat_messages(prompt: str) -> list[dict[str, str]]:
    """Convert Curie's tagged prompt into messages for the model chat template."""
    from llm.chat_prompt import ChatPrompt

    if isinstance(prompt, ChatPrompt):
        return prompt.messages
    marker = "\nUser:"
    if marker in prompt:
        context, user_turn = prompt.rsplit(marker, 1)
        user_turn = re.sub(r"\nAssistant:\s*$", "", user_turn).strip()
        context = re.sub(r"^System:\s*", "", context.strip())
        return [
            {"role": "system", "content": context},
            {"role": "user", "content": user_turn},
        ]
    return [{"role": "user", "content": prompt}]


def _response_quality_ok(response: str) -> bool:
    """Return True when *response* passes basic quality checks.

    A failed check triggers a quality-retry in ``ask_llm`` with a higher
    temperature, giving the model a second chance to produce useful output.
    Deliberately brief replies such as "Yes." or "Salut." are valid; response
    length belongs to the caller's conversation policy, not this low-level
    transport. Retrying those answers doubles latency and can make them worse.
    """
    if not response or not response.strip():
        return False
    if response.startswith("[Error"):
        return False
    words = response.split()
    if not any(character.isalnum() for character in response):
        return False
    stripped = response.strip()
    normalized = re.sub(r"[^a-z0-9]+", " ", stripped.casefold()).strip()
    incomplete_openers = {
        "here",
        "here are",
        "here is",
        "here are three",
        "sure here",
        "okay here",
        "certainly here",
        "of course here",
        "let me",
    }
    if normalized in incomplete_openers or stripped.endswith((":", "-")):
        return False
    if len(words) <= 3 and stripped[-1] not in ".!?":
        valid_bare_reply = normalized in {
            "yes",
            "no",
            "okay",
            "ok",
            "done",
            "sure",
            "thanks",
            "thank you",
            "anytime",
            "hello",
            "hi",
            "salut",
            "bonjour",
            "welcome",
            "understood",
        }
        if not valid_bare_reply:
            return False
    # Sanity filter produces short apology strings when output is garbled
    if response.startswith("I apologize") and len(words) < 20:
        return False
    if response.startswith("I'm having trouble") and len(words) < 20:
        return False
    return True


def ask_llm(
    prompt,
    model_name=None,
    temperature=0.7,
    max_tokens=None,
    role=None,
    owner_scope=None,
    on_delta=None,
):
    """Query the local llama.cpp model.

    Token budget
    ------------
    When *max_tokens* is ``None`` (the default) the function computes the
    maximum tokens available after the prompt:

        available = MODEL_CONTEXT_SIZE - prompt_tokens - CONTEXT_BUFFER_TOKENS

    and uses that as the token budget.  This means the model can produce as
    long a response as the context window allows — no artificial cap is applied.
    Pass an explicit integer only when you intentionally want to constrain the
    response length (e.g. for short summaries).

    Quality retry
    -------------
    If the first inference attempt produces a response that is too short or
    repetitive, the call is retried once with a slightly higher temperature to
    encourage more diverse token generation.
    """
    # Internal raw draft callback. Review/finalization still owns delivery.
    # Streaming is deliberately restricted to ordinary local chat; specialist
    # and JSON paths retain their existing atomic response contract.
    if on_delta is not None and (
        not callable(on_delta)
        or role not in {None, "general", "fast"}
        or getattr(prompt, "json_output", False)
    ):
        raise ValueError("unsupported_stream_request")
    if (
        os.getenv("CURIE_INFERENCE_SOCKET")
        and os.getenv("CURIE_INFERENCE_WORKER") != "1"
    ):
        from llm.gateway_failover import request_with_failover

        if on_delta is not None:
            from llm.local_gateway import request_stream

            return request_stream(
                prompt,
                on_delta,
                model_name=model_name,
                temperature=temperature,
                max_tokens=max_tokens,
                role=role,
                owner_scope=owner_scope,
            )

        try:
            return request_with_failover(
                prompt,
                model_name=model_name,
                temperature=temperature,
                max_tokens=max_tokens,
                role=role,
                owner_scope=owner_scope,
            )
        except (OSError, ValueError, KeyError):
            return "[Error: shared local inference gateway unavailable]"
    if role == "alternate":
        from llm.alternate import ask_ollama, enabled

        if not enabled() or os.getenv("CURIE_INFERENCE_WORKER") != "1":
            return "[Error: alternate requires the enabled shared worker]"
        # The worker serializes requests. Release its resident GGUFs before
        # Ollama allocates the alternate on the same shared-memory GPU.
        from services.runtime_kernel import model_supervisor

        supervisor = model_supervisor()
        with _model_lazy_lock:
            while llama_models_cache:
                name, model = llama_models_cache.popitem(last=False)
                _close_cached_model(name, model)
                if supervisor is not None:
                    supervisor.remove(name, False)
        gc.collect()
        alt_response = ask_ollama(
            prompt, temperature=temperature, max_tokens=max_tokens
        )
        return (
            alt_response
            if getattr(prompt, "json_output", False)
            else _sanity_filter_response(alt_response)
        )

    # Periodically trigger garbage collection
    _trigger_garbage_collection()

    provider = llm_config.get("provider", "llama.cpp")

    if provider == "openai":
        return "[Error: use llm.providers.ask_best_provider for cloud providers]"

    elif provider == "llama.cpp":

        # In auto mode, lightweight conversations can run on the efficient
        # Ryzen AI NPU model. Any startup or inference failure falls through to
        # the stronger GGUF CPU/GPU path below.
        try:
            from llm.accelerators import ask_npu, should_use_npu

            want_json = bool(getattr(prompt, "json_output", False))
            if on_delta is None and (
                str(role).lower() == "npu" or (not want_json and should_use_npu(prompt))
            ):
                npu_response = ask_npu(
                    prompt, temperature, max_tokens, json_output=want_json
                )
                if npu_response and not want_json:
                    npu_response = _sanity_filter_response(npu_response)
                if npu_response and (want_json or _response_quality_ok(npu_response)):
                    return npu_response
                if npu_response:
                    logger.info(
                        "NPU response quality check failed; falling back to the general model"
                    )
        except Exception as accelerator_exc:
            logger.warning("NPU path unavailable; falling back: %s", accelerator_exc)

        if Llama is None:
            return "[Error: llama_cpp not installed]"

        # Decide which model filename to use
        role_key = str(role or "").strip().lower()
        role_model = (
            os.getenv(f"LLM_{role_key.upper()}_MODEL", "")
            if role_key and role_key != "npu"
            else ""
        )
        if not role_model and role_key == "agent":
            role_model = os.getenv("LLM_CODING_MODEL", "")
        elif not role_model and role_key == "npu":
            role_model = os.getenv("LLM_FAST_MODEL", "")
        preferred_model = (
            model_name
            or role_model
            or os.getenv("LLM_GENERAL_MODEL", "")
            or llm_config.get("model_path")
            or DEFAULT_LLAMA_MODEL
        )
        if os.getenv("CURIE_INFERENCE_WORKER") == "1" and not os.path.isfile(
            os.path.join("models", preferred_model)
        ):
            return "[Error: configured model is unavailable in shared inference worker]"
        prompt = _apply_generation_controls(prompt, preferred_model, role=role)
        think_for_turn = _should_enable_thinking_for_turn(role, prompt)
        cache_model_key = (
            f"{preferred_model}:think" if think_for_turn else preferred_model
        )

        # Model identity is part of the cache key: parallel specialists must
        # never receive an answer generated by a different local model.
        _cache_key_tokens = max_tokens if max_tokens is not None else 0
        if owner_scope is not None:
            cached_response = ResponseCache.get(
                prompt,
                temperature,
                _cache_key_tokens,
                cache_model_key,
                str(owner_scope),
            )
            if cached_response:
                if on_delta is not None:
                    on_delta(cached_response)
                return cached_response

        # Try to use cached model first
        llama_model = None

        # If a background preload is running and hasn't finished yet, wait for
        # it before attempting a lazy-load ourselves.  This avoids two threads
        # racing to load the same GGUF file simultaneously.
        if _background_preload_started and not _model_load_event.is_set():
            logger.info("Waiting for background LLM preload to complete…")
            _model_load_event.wait(timeout=_PRELOAD_WAIT_TIMEOUT)

        # Check if preferred model is already cached (protected by _model_lazy_lock)
        with _model_lazy_lock:
            if preferred_model in llama_models_cache:
                selected_model = preferred_model
                llama_model = llama_models_cache[preferred_model]
                llama_models_cache.move_to_end(preferred_model)
                _model_last_used[selected_model] = time.monotonic()
            else:
                # Only fall back to a cached model if the requested model file
                # does not exist on disk; otherwise we must load the right model.
                preferred_path = os.path.join("models", preferred_model)
                if not os.path.exists(preferred_path):
                    for cached_name in llama_models_cache:
                        selected_model = cached_name
                        llama_model = llama_models_cache[cached_name]
                        _model_last_used[selected_model] = time.monotonic()
                        logger.info(
                            f"Preferred model not found on disk; using cached model: {cached_name}"
                        )
                        break

        # Lazy-load with fallback if no cached model available.
        # The lock prevents multiple concurrent callers from each trying to
        # load the model file at the same time (e.g. first burst of messages).
        if llama_model is None:
            with _model_lazy_lock:
                # Re-check inside the lock — another thread may have loaded it.
                if preferred_model in llama_models_cache:
                    llama_model = llama_models_cache[preferred_model]
                    selected_model = preferred_model
                    llama_models_cache.move_to_end(preferred_model)
                elif not os.path.exists(os.path.join("models", preferred_model)):
                    for cached_name in llama_models_cache:
                        llama_model = llama_models_cache[cached_name]
                        selected_model = cached_name
                        break
                if llama_model is None:
                    if os.getenv("CURIE_INFERENCE_WORKER") == "1":
                        _evict_for_shared_worker(preferred_model)
                    logger.info(
                        f"No cached model, attempting to load with fallback (preferred: {preferred_model})"
                    )
                    model, model_name_loaded = _load_model_with_fallback(
                        preferred_model
                    )
                    if model is None or model_name_loaded is None:
                        return "[Error: Failed to load any available model]"
                    if (
                        os.getenv("CURIE_INFERENCE_WORKER") == "1"
                        and model_name_loaded != preferred_model
                    ):
                        model.close()
                        return "[Error: configured model failed; model substitution refused]"
                    llama_models_cache[model_name_loaded] = model
                    _model_inference_locks.setdefault(model_name_loaded, Lock())
                    llama_model = model
                    selected_model = model_name_loaded
                    # Clean up excess models to prevent memory bloat
                    _cleanup_excess_models()

        inference_lock = _model_inference_locks.setdefault(selected_model, Lock())

        # Compute the effective token budget under the model's inference lock:
        # - Tokenise the prompt precisely using the loaded model's tokeniser.
        # - When max_tokens is None, use ALL available context-window space so
        #   the response is never artificially truncated.
        available_tokens_known: int | None = None
        try:
            with inference_lock:
                prompt_tokens = len(llama_model.tokenize(prompt.encode("utf-8")))
            available_tokens = (
                MODEL_CONTEXT_SIZE - prompt_tokens - CONTEXT_BUFFER_TOKENS
            )
            available_tokens_known = available_tokens

            if available_tokens < MIN_AVAILABLE_TOKENS:
                return (
                    f"[Error: Prompt too long ({prompt_tokens} tokens). "
                    f"Maximum context is {MODEL_CONTEXT_SIZE} tokens.]"
                )

            if max_tokens is None:
                # Dynamic mode: use all available space
                effective_max_tokens = available_tokens
            else:
                # Caller-specified cap — never exceed available space
                effective_max_tokens = min(max_tokens, available_tokens)

        except Exception as tokenize_exc:
            logger.debug(
                "Tokenization failed (%s); using fallback budget", tokenize_exc
            )
            if max_tokens is None:
                effective_max_tokens = FALLBACK_MAX_TOKENS
            else:
                effective_max_tokens = min(max_tokens, FALLBACK_MAX_TOKENS)

        def _run_inference(temp: float) -> str:
            use_chat_template = os.getenv("LLM_USE_CHAT_TEMPLATE", "true").lower() in (
                "1",
                "true",
                "yes",
            )
            if use_chat_template and hasattr(llama_model, "create_chat_completion"):
                output_options = (
                    {
                        "response_format": {
                            "type": "json_object",
                            **(
                                {"schema": prompt.json_schema}
                                if getattr(prompt, "json_schema", None) is not None
                                else {}
                            ),
                        }
                    }
                    if getattr(prompt, "json_output", False)
                    else {}
                )
                tool_options = (
                    {
                        "tools": prompt.tools,
                        **(
                            {"tool_choice": prompt.tool_choice}
                            if getattr(prompt, "tool_choice", None) is not None
                            else {}
                        ),
                    }
                    if getattr(prompt, "tools", None) and on_delta is None
                    else {}
                )
                think_handler = getattr(llama_model, "_curie_chat_handler_think", None)
                nothink_handler = getattr(
                    llama_model, "_curie_chat_handler_nothink", None
                )
                active_think = bool(think_for_turn and think_handler is not None)
                budget = _thinking_budget_tokens() if active_think else 0
                call_max_tokens = effective_max_tokens
                if active_think and max_tokens is not None and budget > 0:
                    bumped = effective_max_tokens + budget
                    call_max_tokens = (
                        min(bumped, available_tokens_known)
                        if available_tokens_known is not None
                        else bumped
                    )
                extra_options: dict[str, object] = {}
                if active_think and budget > 0:
                    close_id = getattr(llama_model, "_curie_think_close_token_id", None)
                    proc = _make_thinking_budget_processor(close_id, budget)
                    if proc is not None:
                        lp_list_cls = (
                            getattr(_llama_cpp, "LogitsProcessorList", None)
                            if _llama_cpp is not None
                            else None
                        )
                        extra_options["logits_processor"] = (
                            lp_list_cls([proc]) if lp_list_cls is not None else [proc]
                        )

                swapped_handler = False
                prev_handler = getattr(llama_model, "chat_handler", None)
                if active_think and think_handler is not None:
                    llama_model.chat_handler = think_handler
                    swapped_handler = True
                elif not think_for_turn and nothink_handler is not None:
                    llama_model.chat_handler = nothink_handler
                    swapped_handler = True

                try:
                    result = llama_model.create_chat_completion(
                        messages=_prompt_to_chat_messages(prompt),
                        max_tokens=call_max_tokens,
                        temperature=temp,
                        repeat_penalty=1.1,
                        top_p=0.95,
                        top_k=40,
                        **({"stream": True} if on_delta is not None else {}),
                        **output_options,
                        **tool_options,
                        **extra_options,
                    )
                    if on_delta is not None:
                        pieces = []
                        stripper = None
                        if active_think:
                            from llm.streaming import ThinkTagStripper

                            stripper = ThinkTagStripper(start_inside_think=True)
                        try:
                            for event in result:
                                choices = event.get("choices", [])
                                delta = (
                                    choices[0].get("delta", {}).get("content")
                                    if choices
                                    else None
                                )
                                if delta:
                                    pieces.append(delta)
                                    if stripper is not None:
                                        visible = stripper.feed(delta)
                                        if visible:
                                            on_delta(visible)
                                    else:
                                        on_delta(delta)
                            if stripper is not None:
                                tail = stripper.flush()
                                if tail:
                                    on_delta(tail)
                        finally:
                            close = getattr(result, "close", None)
                            if close is not None:
                                close()
                        raw = "".join(pieces)
                    else:
                        msg = result["choices"][0]["message"]
                        normalized_tools = (
                            _normalize_native_tool_calls(msg)
                            if getattr(prompt, "tools", None)
                            else None
                        )
                        if normalized_tools is not None:
                            return normalized_tools
                        raw = msg.get("content") or ""
                finally:
                    if swapped_handler:
                        llama_model.chat_handler = prev_handler
                raw = raw.strip()
            elif on_delta is not None:
                return "[Error: streaming requires a chat-template backend]"
            elif getattr(prompt, "json_output", False):
                return "[Error: constrained JSON requires a chat-template backend]"
            else:
                result = llama_model(
                    prompt,
                    max_tokens=effective_max_tokens,
                    stop=["</s>", "User:", "user:", "\nUser:", "\nuser:"],
                    temperature=temp,
                    repeat_penalty=1.1,
                    top_p=0.95,
                    top_k=40,
                )
                if isinstance(result, dict) and "choices" in result:
                    raw = result["choices"][0]["text"].strip()
                elif hasattr(result, "choices"):
                    raw = result.choices[0].text.strip()
                else:
                    raw = str(result)
            # Presentation cleanup must not rewrite a machine-readable verdict.
            # The coordinator validates the entire JSON object before delivery.
            return (
                raw
                if getattr(prompt, "json_output", False)
                else _sanity_filter_response(raw)
            )

        supervisor = None
        supervisor_acquired = False
        try:
            from services.runtime_kernel import model_supervisor

            supervisor = model_supervisor()
            if supervisor is not None and selected_model:
                supervisor_acquired = bool(
                    supervisor.acquire(selected_model, int(time.time() * 1000))
                )
        except RuntimeError:
            raise
        except Exception as exc:
            logger.debug("Model supervisor lease failed: %s", exc)

        try:
            with inference_lock:
                response = _run_inference(temperature)

            # Quality retry: if the first attempt produces a very short or
            # apology-only response, retry once with a slightly higher temperature
            # to encourage more diverse, complete output. Exempt structured JSON
            # outputs where compact payloads like '{}' or '{"verdict":"pass"}' are valid.
            if (
                on_delta is None
                and not getattr(prompt, "json_output", False)
                and _response_quality_ok(response) is False
            ):
                logger.info(
                    "Response quality check failed (len=%d words); retrying with higher temperature",
                    len(response.split()),
                )
                retry_temp = min(temperature + 0.2, 1.0)
                with inference_lock:
                    response2 = _run_inference(retry_temp)
                if _response_quality_ok(response2) or len(response2) > len(response):
                    response = response2

            # Cache only non-empty, non-error responses under consistent keys
            if (
                owner_scope is not None
                and response
                and not response.startswith("[Error")
                and (
                    getattr(prompt, "json_output", False)
                    or _response_quality_ok(response)
                )
            ):
                ResponseCache.set(
                    prompt,
                    temperature,
                    _cache_key_tokens,
                    response,
                    cache_model_key,
                    str(owner_scope),
                )
                if selected_model != preferred_model:
                    selected_cache_key = (
                        f"{selected_model}:think" if think_for_turn else selected_model
                    )
                    ResponseCache.set(
                        prompt,
                        temperature,
                        _cache_key_tokens,
                        response,
                        selected_cache_key,
                        str(owner_scope),
                    )

            return response
        except Exception as e:
            if on_delta is not None:
                raise  # Preserve cancellation; never replace an emitted draft.
            return f"[Error during inference: {e}]"
        finally:
            if selected_model:
                _model_last_used[selected_model] = time.monotonic()
            if supervisor is not None and supervisor_acquired and selected_model:
                try:
                    supervisor.release(selected_model, int(time.time() * 1000))
                except Exception:
                    pass
    else:
        return "[Error: Unsupported LLM provider]"


def get_available_models():
    return AVAILABLE_MODELS


import re


def _sanity_filter_response(response: str) -> str:
    """
    Applies sanity checks to LLM output to prevent nonsense/derailed responses.
    - Checks for excessive repetition
    - Validates minimum coherence
    - Filters gibberish
    """
    # Direct specialist and ensemble callers bypass connector sanitation, so
    # enforce the hidden-reasoning boundary at the model manager too.
    response = clean_assistant_reply(response)
    if not response or len(response.strip()) == 0:
        return "I'm having trouble formulating a response. Could you rephrase that?"

    # Strip fenced code blocks before gibberish/repetition checks so valid code
    # indentation, ASCII diagrams, or repeated numeric tokens are never wiped.
    prose_only = re.sub(r"```.*?```", " ", response, flags=re.S)

    # Check for excessive gibberish repetition (e.g., "aaaaaaaaaaa"), while
    # allowing legitimate digits (e.g., IEEE-754 "0.30000000000000004"),
    # whitespace indentation, and Markdown dividers ("-----------").
    if re.search(r"([^\s\d\-=_*`~#.|])\1{10,}", prose_only):
        return "I apologize, I seem to have generated an invalid response. Could you try asking again?"

    # Catch degenerate n-gram phrase loops (same 3-6 word phrase repeated 4+ times).
    if re.search(r"\b(\w+(?:\s+\w+){2,5})\b(?:\s+\1){3,}", prose_only, re.I):
        return "I apologize, I seem to have generated an invalid response. Could you try asking again?"

    # Check for excessive consecutive word repetition in prose
    words = prose_only.split()
    if len(words) > 5:
        max_consecutive = 1
        current_consecutive = 1
        for i in range(1, len(words)):
            if words[i].lower() == words[i - 1].lower():
                current_consecutive += 1
                max_consecutive = max(max_consecutive, current_consecutive)
            else:
                current_consecutive = 1

        if max_consecutive > 3:
            return "I apologize, I seem to have generated an invalid response. Could you try asking again?"

    # Check for minimum reasonable length (but allow short valid responses)
    if len(response) < 2:
        return "I'm not sure how to respond to that."

    # Note: Non-ASCII check removed to allow multilingual content (French, etc.)
    # Curie uses French phrases like 'C'est intéressant!' which contain accented characters

    # Response passes all sanity checks
    return response


def clean_assistant_reply(reply: str) -> str:
    """
    Removes leading speaker tags, meta-notes, system prompts, and repeated lines.
    Prevents persona leakage and meta-commentary from reaching users.
    """
    # Remove leading speaker tag (Curie:, Assistant:, etc.) if present
    reply = reply.strip()

    # GPT-OSS emits Harmony channels. Only the final channel is user-visible.
    # Never fall back to returning an analysis channel when generation ends
    # before the final marker, since that would expose private reasoning.
    if "<|channel|>" in reply or "<|message|>" in reply:
        final = re.search(
            r"<\|channel\|>final<\|message\|>(.*?)(?=<\|(?:channel|end)\|>|\Z)",
            reply,
            flags=re.IGNORECASE | re.DOTALL,
        )
        reply = final.group(1).strip() if final else ""

    # Build speaker tag pattern including custom persona name from environment
    speaker_tags = ["Curie", "Assistant", "AI", "System"]
    custom_persona_name = os.getenv("ASSISTANT_NAME")
    if custom_persona_name and custom_persona_name not in speaker_tags:
        speaker_tags.append(custom_persona_name)

    # Create regex pattern with all speaker tags
    speaker_pattern = (
        r"^(" + "|".join(re.escape(tag) + ":" for tag in speaker_tags) + r")\s*"
    )
    reply = re.sub(speaker_pattern, "", reply, flags=re.IGNORECASE)

    # Remove common meta-note patterns
    # Patterns that span multiple lines (use DOTALL to match . across newlines)
    multiline_patterns = [
        # Bracketed meta-notes
        r"\[Note:.*?\]",  # [Note: ...]
        r"\(Note:.*?\)",  # (Note: ...)
        r"\[System:.*?\]",  # [System: ...]
        r"\[Meta:.*?\]",  # [Meta: ...]
        r"\[Internal:.*?\]",  # [Internal: ...]
        r"\[DEBUG:.*?\]",  # [DEBUG: ...]
        r"\[Reasoning:.*?\]",  # [Reasoning: ...]
        r"\[Thought:.*?\]",  # [Thought: ...]
        r"\[Thinking:.*?\]",  # [Thinking: ...]
        r"\[Analysis:.*?\]",  # [Analysis: ...]
        r"\[Context:.*?\]",  # [Context: ...]
        r"\[Info:.*?\]",  # [Info: ...]
        r"\[Warning:.*?\]",  # [Warning: ...]
        r"\[Error:.*?\]",  # [Error: ...]
        r"\[Response:.*?\]",  # [Response: ...]
        r"\[Output:.*?\]",  # [Output: ...]
        # Parenthetical meta-notes
        r"\(System:.*?\)",  # (System: ...)
        r"\(Meta:.*?\)",  # (Meta: ...)
        r"\(Internal:.*?\)",  # (Internal: ...)
        r"\(Thinking:.*?\)",  # (Thinking: ...)
        r"\(Thought:.*?\)",  # (Thought: ...)
        # XML-style thinking tags
        r"<think>.*?</think>",  # <think>...</think>
        r"<thinking>.*?</thinking>",  # <thinking>...</thinking>
        r"<thought>.*?</thought>",  # <thought>...</thought>
        r"<reasoning>.*?</reasoning>",  # <reasoning>...</reasoning>
        r"<analysis>.*?</analysis>",  # <analysis>...</analysis>
        r"<internal>.*?</internal>",  # <internal>...</internal>
        r"<meta>.*?</meta>",  # <meta>...</meta>
        r"<context>.*?</context>",  # <context>...</context>
        # Instruction markers (various formats)
        r"\[INST\].*?\[/INST\]",  # [INST]...[/INST]
        r"<<INST>>.*?<</INST>>",  # <<INST>>...</INST>>
        r"<\|im_start\|>.*?<\|im_end\|>",  # ChatML format
        r"\[SYSTEM\].*?\[/SYSTEM\]",  # [SYSTEM]...[/SYSTEM]
        r"<<SYS>>.*?<</SYS>>",  # <<SYS>>...</SYS>>
        r"(?m:^(?:<s>[^\n]*?</s>)$)",  # Special tokens on their own line
        r"###\s*Instruction:.*?###",  # ### Instruction: ... ###
        r"###\s*System:.*?###",  # ### System: ... ###
    ]
    for pattern in multiline_patterns:
        reply = re.sub(pattern, "", reply, flags=re.IGNORECASE | re.DOTALL)

    # Templates with enable_thinking=true pre-open <think> inside the prompt, so
    # model output starts mid-thought and contains only the closing </think> tag.
    reply = re.sub(
        r"\A.*?</(?:think|thinking|thought|reasoning|analysis)>\s*",
        "",
        reply,
        count=1,
        flags=re.IGNORECASE | re.DOTALL,
    )
    # Never expose unclosed hidden reasoning if generation stopped mid-thought.
    reply = re.sub(
        r"<(?:think|thinking|thought|reasoning|analysis)>.*\Z",
        "",
        reply,
        flags=re.IGNORECASE | re.DOTALL,
    )

    # Line-anchored patterns (use MULTILINE so ^ and $ match line boundaries)
    # These should only remove content on a single line, not span multiple lines
    line_anchored_patterns = [
        r"^\*\*Note:\*\*.*?$",  # **Note:** at start of line
        r"^\*\*System:\*\*.*?$",  # **System:** at start of line
        r"^\*\*Meta:\*\*.*?$",  # **Meta:** at start of line
        r"^Note:.*?$",  # Note: at start of line
        r"^System:.*?$",  # System: at start of line
        r"^Meta:.*?$",  # Meta: at start of line
    ]
    for pattern in line_anchored_patterns:
        reply = re.sub(pattern, "", reply, flags=re.IGNORECASE | re.MULTILINE)

    # Sanitization must not destroy the answer. Advice such as "you should"
    # and repeated code lines are legitimate content, not prompt leakage.
    # Preserve Markdown paragraphs, lists, table rows and code indentation.
    cleaned = []
    fenced = False
    for line in reply.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        if not fenced and re.match(
            r"^\s*(?:Your (?:name|role) is|You are (?:Curie|an AI|a helpful assistant)\b|"
            r"My (?:system )?instructions (?:say|are)|As (?:an AI|a language model)\b)",
            line,
            re.I,
        ):
            continue
        cleaned.append(line.rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(cleaned)).strip()
