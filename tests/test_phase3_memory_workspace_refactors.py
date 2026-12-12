"""Regression and feature tests for Phase 3: FTS5/graph/threads, workspace, refactors."""

from __future__ import annotations

from pathlib import Path
import tomllib

import pytest

from agent.tooling.contracts import ToolContext

# ─── Muse/Dot-style SQLite FTS5, entity graph, and ongoing threads ───────────


def test_memory_service_fts5_search_owner_isolation_and_tombstones():
    from memory.service import get_memory_service

    svc = get_memory_service(reset=True)
    r1 = svc.remember(
        "owner-a",
        predicate="favorite_drink",
        value="matcha latte with oat milk",
        type="preference",
        evidence="I love drinking matcha latte in the morning",
    )
    r2 = svc.remember(
        "owner-b",
        predicate="favorite_drink",
        value="matcha espresso fusion",
        type="preference",
        evidence="Owner B likes matcha",
    )
    assert r1 is not None and r2 is not None

    # BM25 FTS5 finds owner-a's record and never leaks owner-b's
    hits = svc.search_fulltext("owner-a", "matcha oat")
    assert [rec.record_id for rec in hits] == [r1.record_id]

    # Punctuation / FTS operator characters in user text never raise syntax errors
    safe_hits = svc.search_fulltext("owner-a", 'matcha "OR" (NOT: ???) --')
    assert [rec.record_id for rec in safe_hits] == [r1.record_id]

    # Invalidating/tombstoning removes the record from FTS5 immediately
    assert svc.invalidate("owner-a", r1.record_id, reason="user changed taste") is True
    assert svc.search_fulltext("owner-a", "matcha oat") == []


def test_memory_entity_graph_ongoing_threads_and_dossier():
    from memory.service import get_memory_service

    svc = get_memory_service(reset=True)
    fact = svc.remember(
        "owner-1",
        predicate="current_project",
        value="Migrating Curie AI to SQLite FTS5",
        type="project",
        evidence="Working on Curie AI memory architecture",
    )
    assert fact is not None

    # Entity creation, deduplication, mention increment, secret rejection, and linking
    ent = svc.upsert_entity(
        "owner-1",
        name="Curie AI",
        kind="project",
        aliases=["Curie"],
        summary="Personal assistant project",
        attributes={"db": "sqlite"},
    )
    assert ent is not None and ent.mention_count == 1
    ent2 = svc.upsert_entity(
        "owner-1",
        name="Curie AI",
        kind="project",
        aliases=["C.U.R.I.E."],
    )
    assert ent2 is not None and ent2.entity_id == ent.entity_id
    assert ent2.mention_count == 2
    assert set(ent2.aliases) == {"Curie", "C.U.R.I.E."}
    svc.link_entity("owner-1", ent.entity_id, fact.record_id, relation="about")

    # Secret material is rejected from entities & threads
    assert (
        svc.upsert_entity(
            "owner-1",
            name="Secret Note",
            summary="my api_key is sk-abcdefghijklmnop123456",
        )
        is None
    )
    assert (
        svc.upsert_thread(
            "owner-1",
            title="Vault setup",
            open_loops=["rotate password=supersecret"],
        )
        is None
    )

    # Ongoing threads & open loop resolution
    thread = svc.upsert_thread(
        "owner-1",
        title="Curie Architecture Overhaul",
        summary="SQLite-first memory and Rust workspace",
        open_loops=["Verify FTS5 recall", "Ship Phase 3"],
    )
    assert thread is not None
    assert len(thread.open_loops) == 2

    updated = svc.resolve_thread_loop("owner-1", thread.thread_id, "Verify FTS5 recall")
    assert updated is not None
    assert updated.open_loops == ("Ship Phase 3",)

    # Owner isolation on entities and threads
    assert svc.list_entities("owner-2") == []
    assert svc.list_threads("owner-2") == []

    # Muse/Dot-style structured dossier combines core, relevant, entities, threads
    dossier = svc.build_dossier("owner-1", "Curie AI SQLite FTS5")
    assert dossier["owner_id"] == "owner-1"
    assert any(item["name"] == "Curie AI" for item in dossier["mentioned_entities"])
    assert any(
        item["title"] == "Curie Architecture Overhaul"
        for item in dossier["active_threads"]
    )
    assert any(
        item["predicate"] == "current_project" for item in dossier["relevant_memories"]
    )


# ─── Legacy unsafe skill quarantine ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_quarantined_legacy_skills_fail_closed_by_default(monkeypatch):
    from agent.tooling import specialist_tools

    for var in (
        "CURIE_ENABLE_SECURITY_SKILLS",
        "CURIE_ENABLE_LEGACY_CODING_SKILLS",
        "CURIE_ENABLE_LEGACY_CODING_TOOLS",
    ):
        monkeypatch.delenv(var, raising=False)

    ctx = ToolContext(internal_id="owner-1", platform="telegram")
    # Legacy coding skill returns None by default so coding questions fall through to the LLM
    assert await specialist_tools.coding("explain this python code", ctx) is None
    for fn in (
        specialist_tools.network_analyzer,
        specialist_tools.network_scanner,
        specialist_tools.http_interceptor,
    ):
        with pytest.raises(PermissionError):
            await fn("test query", ctx)

    import agent.skills as skills_pkg

    for name in (
        "handle_coding_query",
        "handle_network_scanner_query",
        "handle_network_analyzer_query",
        "handle_http_interceptor_query",
    ):
        assert not hasattr(skills_pkg, name)


# ─── Unified Cargo workspace verification ────────────────────────────────────


def test_native_cargo_workspace_unifies_all_seven_crates():
    repo_root = Path(__file__).resolve().parent.parent
    workspace_toml = tomllib.loads((repo_root / "native" / "Cargo.toml").read_text())
    members = workspace_toml["workspace"]["members"]
    assert set(members) == {
        "api_voice_runtime",
        "connector_gateway",
        "device_resolver",
        "media_transport",
        "memory_kernel",
        "runtime_kernel",
        "task_engine",
    }
    assert workspace_toml["profile"]["release"]["panic"] == "unwind"
    assert (repo_root / "native" / "Cargo.lock").is_file()
    for crate in members:
        crate_dir = repo_root / "native" / crate
        assert (crate_dir / "Cargo.toml").is_file()
        assert (crate_dir / "pyproject.toml").is_file()
        assert not (crate_dir / "Cargo.lock").exists()


# ─── Monolith decomposition & backward-compatible re-exports ─────────────────


def test_decomposed_modules_and_reexports_preserve_behavior():
    from agent import chat_workflow, intent_router
    from agent.intents import calendar_intent, home_intent
    from agent import workflow_caches, workflow_history
    from services import proactive_companion, proactive_messaging

    # Backward-compatible identities on original modules
    assert chat_workflow.MessageDedupeCache is workflow_caches.MessageDedupeCache
    assert chat_workflow.PromptCache is workflow_caches.PromptCache
    assert chat_workflow._select_relevant_facts is workflow_caches.select_relevant_facts
    assert intent_router._home_target is home_intent.home_target
    assert intent_router._calendar_window is calendar_intent.calendar_window
    assert (
        proactive_messaging._validate_model_companion_message
        is proactive_companion._validate_model_companion_message
    )

    # Extracted helpers work directly
    assert home_intent.home_target("the living room lamp please") == "living room lamp"
    assert workflow_history.history_entry_fingerprint(("user", "hi"))
    assert "slack" in proactive_messaging._PLATFORM_TO_COL
    assert "signal" in proactive_messaging._PLATFORM_TO_COL
    assert "slack" in proactive_messaging._DEFAULT_PLATFORM_PRIORITY
    assert "signal" in proactive_messaging._DEFAULT_PLATFORM_PRIORITY
