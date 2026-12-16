"""Global offline-test isolation and lifecycle boundaries."""

from __future__ import annotations

# Import real application packages before test-module collection. This prevents
# optional-dependency shims from replacing whole Curie packages in sys.modules.
import llm as _real_llm  # noqa: F401
import memory as _real_memory  # noqa: F401

import pytest

# Offline jobs stub the optional Telegram SDK in connector test modules. Keep
# real exception types (not MagicMocks), so transport retry tests exercise the
# same catch boundaries without requiring a live bot SDK in lightweight CI.
try:
    import telegram.error  # noqa: F401
except ModuleNotFoundError:
    import sys
    from types import ModuleType

    errors = ModuleType("telegram.error")
    errors.BadRequest = type("BadRequest", (Exception,), {})
    errors.NetworkError = type("NetworkError", (Exception,), {})
    sys.modules["telegram.error"] = errors


@pytest.fixture(autouse=True)
def isolated_runtime(monkeypatch, tmp_path, request):
    """Give every test isolated persistence and clean process-global caches."""
    from agent.tooling import policies
    from memory import local_store
    from memory.repositories import reset_repositories
    from memory.session_store import reset_session_manager
    from utils import conversions, weather
    from agent.observability import reset_telemetry
    from services.action_previews import preview_store
    from services.contribution_learning import contribution_learning
    from services.resource_governor import resource_governor
    from services.self_diagnostics import diagnostic_monitor
    from collections import deque

    # These singleton services can be imported before the fixture runs.
    # Isolate their objects as well as environment defaults so repeated offline
    # suites neither consume live budgets nor inherit persisted test usage.
    monkeypatch.setenv("CURIE_RESOURCE_BUDGET_PATH", str(tmp_path / "budgets.json"))
    monkeypatch.setenv("CURIE_DIAGNOSTICS_PATH", str(tmp_path / "diagnostics.json"))
    monkeypatch.setattr(resource_governor, "path", tmp_path / "budgets.json")
    monkeypatch.setattr(resource_governor, "_events", [])
    monkeypatch.setattr(diagnostic_monitor, "path", tmp_path / "diagnostics.json")
    monkeypatch.setattr(diagnostic_monitor, "_records", deque(maxlen=250))

    # Preview and contribution tests must never touch the operator's live state.
    monkeypatch.setattr(preview_store, "root", tmp_path / "action-previews")
    monkeypatch.setattr(
        contribution_learning, "root", tmp_path / "contribution-learning"
    )

    monkeypatch.delenv("POSTGRES_HOST", raising=False)
    monkeypatch.delenv("MONGODB_URI", raising=False)
    try:
        from llm.manager import reset_runtime_state

        reset_runtime_state(unload_models=False)
        # Offline tests may supply a fake constructor, but must never mmap a
        # production GGUF when the inference socket is cleared below.
        if not request.node.get_closest_marker("model"):
            monkeypatch.setattr("llm.manager.Llama", None)
    except ImportError:
        pass
    for _host_tuning_var in (
        "SESSION_SCOPE",
        "CURIE_UNIFIED_HISTORY",
        "CURIE_CASUAL_TEMPERATURE",
        "CURIE_GENERAL_MAX_TOKENS",
        "CURIE_COMPACT_VOICE_PROMPT",
        "CURIE_TELEGRAM_STREAMING",
        "CURIE_REACT_READ_LOOP",
        "CURIE_EMBEDDINGS_ENABLED",
        "CURIE_NARRATIVE_LLM_EXTRACTION",
        "CURIE_REFLECTION_USE_LLM",
        "CURIE_MEMORY_COMPILER_ENABLED",
        "CURIE_REACT_NATIVE_TOOLS",
        "CURIE_SEARXNG_URL",
        "LLM_PREFIX_CACHE_MB",
        "LLM_EMBEDDING_MODEL",
        "CURIE_EMBEDDING_URL",
        "CURIE_EMBEDDING_PORT",
        "CURIE_DISCORD_STREAMING",
        "CURIE_SLACK_STREAMING",
        "CURIE_PROACTIVE_NATURALIZE_LLM",
        "CURIE_SELF_ENHANCEMENT_DEFAULT_ENABLED",
        "LLM_THINKING_MODE",
        "LLM_THINKING_BUDGET_TOKENS",
        "CURIE_BACKGROUND_NPU_ENABLED",
        "CURIE_INFERENCE_SOCKET",
        "CURIE_INFERENCE_WORKER",
    ):
        monkeypatch.delenv(_host_tuning_var, raising=False)
    # The production circuit breaker defaults to ~/.curie so it survives
    # process restarts. Tests must never read from or write to that live state:
    # a deliberately secret-shaped fixture once tripped the real pipeline and
    # silently forced every subsequent production turn onto the legacy path.
    monkeypatch.setenv(
        "CURIE_PIPELINE_ROLLOUT_STATE", str(tmp_path / "pipeline-rollout.json")
    )
    monkeypatch.setattr(local_store, "_PATH", tmp_path / "memory.sqlite3")
    workspace = tmp_path / "workspace"
    projects = tmp_path / "projects"
    monkeypatch.setattr(policies, "WORKSPACE_ROOT", workspace)
    monkeypatch.setattr(policies, "PROJECTS_ROOT", projects)
    reset_session_manager()
    reset_repositories()
    conversions.reset_cache()
    weather.reset_cache()
    try:
        from utils.circuit_breaker import reset_all_circuit_breakers

        reset_all_circuit_breakers()
    except ImportError:
        pass
    reset_telemetry(path=tmp_path / "telemetry.json")

    try:
        from llm.inference_service import reset_inference_service

        reset_inference_service()
    except ImportError:
        pass
    try:
        from memory.embeddings import clear_embedding_cache, set_embedder

        set_embedder(None)
        clear_embedding_cache()
    except ImportError:
        pass
    try:
        from agent.task_runtime import reset_task_runtime

        reset_task_runtime()
    except ImportError:
        pass
    try:
        from services.credential_vault import reset_remote_store_cache

        reset_remote_store_cache()
    except ImportError:
        pass
    yield
    reset_session_manager()
    reset_repositories()
    conversions.reset_cache()
    weather.reset_cache()
    try:
        from utils.circuit_breaker import reset_all_circuit_breakers

        reset_all_circuit_breakers()
    except ImportError:
        pass
    reset_telemetry(path=tmp_path / "telemetry.json")
    try:
        from memory.embeddings import clear_embedding_cache, set_embedder

        set_embedder(None)
        clear_embedding_cache()
    except ImportError:
        pass
    try:
        from agent.task_runtime import reset_task_runtime

        reset_task_runtime()
    except ImportError:
        pass
