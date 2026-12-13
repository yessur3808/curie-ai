"""Local semantic embeddings for hybrid FTS5 + dense memory recall.

Prefers an existing local OpenAI-compatible embedding endpoint (such as AMD
FastFlowLM serving ``embed-gemma:300m`` on the Ryzen AI NPU) with a fast
timeout and zero-latency fail-open behavior so tests and offline deployments
never block.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import math
import os
import struct
import threading
from typing import Callable, Sequence

logger = logging.getLogger(__name__)

EmbedderFn = Callable[[str], tuple[float, ...] | None]

_LOCK = threading.Lock()
_CUSTOM_EMBEDDER: EmbedderFn | None = None
_CUSTOM_MODEL_NAME: str = "custom"


def set_embedder(embedder: EmbedderFn | None, *, model_name: str = "custom") -> None:
    """Register or clear a process-wide embedding provider (also used in tests)."""
    global _CUSTOM_EMBEDDER, _CUSTOM_MODEL_NAME
    with _LOCK:
        _CUSTOM_EMBEDDER = embedder
        _CUSTOM_MODEL_NAME = str(model_name or "custom")


def active_embedding_model() -> str:
    with _LOCK:
        if _CUSTOM_EMBEDDER is not None:
            return _CUSTOM_MODEL_NAME
    return os.getenv("CURIE_EMBEDDING_MODEL", "embed-gemma:300m").strip()


def embeddings_enabled() -> bool:
    with _LOCK:
        if _CUSTOM_EMBEDDER is not None:
            return True
    raw = os.getenv("CURIE_EMBEDDINGS_ENABLED", "auto").strip().casefold()
    if raw in {"0", "false", "no", "off"}:
        return False
    if raw in {"1", "true", "yes", "on"}:
        return True
    # Auto mode activates only when an explicit endpoint URL or port is configured
    # so unit tests never perform unexpected loopback probes.
    return bool(
        os.getenv("CURIE_EMBEDDING_URL", "").strip()
        or os.getenv("CURIE_EMBEDDING_PORT", "").strip()
    )


def _endpoint_url() -> str:
    explicit = os.getenv("CURIE_EMBEDDING_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    port = os.getenv("CURIE_EMBEDDING_PORT", "").strip()
    if port:
        return f"http://127.0.0.1:{int(port)}/v1/embeddings"
    npu_port = os.getenv("LLM_NPU_PORT", "13306").strip()
    return f"http://127.0.0.1:{int(npu_port)}/v1/embeddings"


def normalize_vector(values: Sequence[float]) -> tuple[float, ...] | None:
    floats = [float(v) for v in values]
    if not floats:
        return None
    norm = math.sqrt(sum(v * v for v in floats))
    if norm <= 0.0 or not math.isfinite(norm):
        return None
    return tuple(v / norm for v in floats)


def pack_vector(vector: Sequence[float]) -> str:
    raw = struct.pack(f"<{len(vector)}f", *vector)
    return base64.b64encode(raw).decode("ascii")


def unpack_vector(
    blob: bytes | bytearray | memoryview | str, dimensions: int
) -> tuple[float, ...]:
    if not blob or dimensions <= 0:
        return ()
    if isinstance(blob, str):
        try:
            raw = base64.b64decode(blob.encode("ascii"))
        except Exception:
            return ()
    elif isinstance(blob, memoryview):
        raw = blob.tobytes()
    else:
        raw = bytes(blob)
    expected = dimensions * 4
    if len(raw) != expected:
        return ()
    return struct.unpack(f"<{dimensions}f", raw)


def cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    if not left or len(left) != len(right):
        return 0.0
    return sum(a * b for a, b in zip(left, right))


def text_digest(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()[:24]


def embed_text(text: str) -> tuple[float, ...] | None:
    """Return a unit-normalized embedding vector for *text*, or None if unavailable."""
    clean = " ".join(str(text or "").split())[:2000]
    if not clean:
        return None
    with _LOCK:
        custom = _CUSTOM_EMBEDDER
    if custom is not None:
        try:
            vec = custom(clean)
            return normalize_vector(vec) if vec else None
        except Exception as exc:
            logger.debug("Custom embedder failed: %s", exc)
            return None
    if not embeddings_enabled():
        return None
    try:
        import requests

        timeout = float(os.getenv("CURIE_EMBEDDING_TIMEOUT_SECONDS", "1.5"))
        response = requests.post(
            _endpoint_url(),
            json={"model": active_embedding_model(), "input": clean},
            timeout=timeout,
        )
        if not response.ok:
            return None
        payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(data, list) and data and isinstance(data[0], dict):
            embedding = data[0].get("embedding")
            if isinstance(embedding, list) and embedding:
                return normalize_vector(embedding)
    except Exception as exc:
        logger.debug("Local embedding request skipped: %s", exc)
    return None


__all__ = [
    "active_embedding_model",
    "cosine_similarity",
    "embed_text",
    "embeddings_enabled",
    "normalize_vector",
    "pack_vector",
    "set_embedder",
    "text_digest",
    "unpack_vector",
]
