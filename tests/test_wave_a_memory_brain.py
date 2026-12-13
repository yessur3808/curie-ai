"""Wave A tests: hybrid embeddings + FTS5 recall, narrative extraction, live dossier, and reflection."""

from __future__ import annotations

import json
import pytest

from memory import local_store
from memory.embeddings import set_embedder
from memory.narrative_extractor import (
    extract_and_persist_narrative,
    extract_narrative_deterministic,
)
from memory.personal_graph import PersonalMemoryGraph
from memory.reflection import run_owner_reflection
from memory.service import (
    MemoryService,
    MemoryTier,
    SQLiteMemoryRepository,
    WriteDecision,
)


@pytest.fixture()
def isolated_memory(tmp_path, monkeypatch):
    monkeypatch.setattr(local_store, "_PATH", tmp_path / "wave_a.sqlite3")
    monkeypatch.setenv("CURIE_RUNTIME_KERNEL", "off")
    local_store._PYTHON_SCHEMA_READY.clear()
    local_store._NATIVE_SCHEMA_READY.clear()
    service = MemoryService(SQLiteMemoryRepository())
    monkeypatch.setattr("memory.service.get_memory_service", lambda: service)
    try:
        yield service
    finally:
        set_embedder(None)


def test_hybrid_semantic_and_fts_recalls_zero_keyword_overlap(isolated_memory):
    def semantic_embedder(text: str):
        low = text.casefold()
        # Map semantically similar "drained from tuesday call" and "stressful sarah meeting"
        # onto the same dense cluster despite sharing zero keywords.
        if any(w in low for w in ("sarah", "stressful", "drained", "tuesday", "call")):
            return (0.95, 0.2, 0.1, 0.0)
        if any(w in low for w in ("ramen", "tokyo", "noodles")):
            return (0.05, 0.95, 0.1, 0.0)
        return (0.1, 0.1, 0.98, 0.0)

    set_embedder(semantic_embedder, model_name="embed-gemma:300m-test")

    rec1 = isolated_memory.remember(
        "owner-a",
        canonical_subject="meeting",
        predicate="episode",
        value="Had a stressful meeting with Sarah about budget cuts",
        tier=MemoryTier.EPISODIC,
        type="episode",
        source="conversation_episode",
    )
    isolated_memory.remember(
        "owner-a",
        canonical_subject="food",
        predicate="preference",
        value="Loves spicy ramen in Tokyo",
        tier=MemoryTier.CORE,
        type="preference",
        source="explicit_user_statement",
    )
    assert rec1 is not None

    # Zero shared words with rec1, yet dense similarity retrieves it via hybrid RRF!
    result = isolated_memory.retrieve(
        "owner-a", "still feeling drained from Tuesday's call", limit=4
    )
    hit_ids = [hit.record.record_id for hit in result.hits]
    assert rec1.record_id in hit_ids

    # Owner isolation must still hold for vector search!
    other = isolated_memory.retrieve(
        "owner-b", "still feeling drained from Tuesday's call", limit=4
    )
    assert other.hits == ()


def test_narrative_extractor_captures_people_places_threads_and_resolutions(
    isolated_memory,
):
    text = (
        "I had coffee with Alex and my sister Maya before flying to Tokyo. "
        "I'm working on the server migration and still need to decide on the lease by Friday."
    )
    det = extract_narrative_deterministic(text)
    names = {e["name"] for e in det["entities"]}
    assert "Maya" in names
    assert "Alex" in names
    assert "Tokyo" in names
    assert det["threads"]
    assert any("lease" in lp.casefold() for lp in det["threads"][0]["open_loops"])

    stats = extract_and_persist_narrative("owner-a", text, source_channel="telegram")
    assert stats["entities"] >= 3
    assert stats["threads"] >= 1

    graph = PersonalMemoryGraph()
    entities = graph.list_entities("owner-a")
    assert any(e.name == "Maya" and e.kind == "person" for e in entities)
    threads = graph.list_threads("owner-a", status="active")
    assert threads
    assert any("lease" in lp.casefold() for lp in threads[0].open_loops)

    # Later turn resolves the open loop naturally.
    res = extract_and_persist_narrative(
        "owner-a", "I finally renewed the lease and finished the server migration!"
    )
    assert res["resolved"] >= 1
    refreshed = graph.list_threads("owner-a", status="active")
    assert not any(
        "lease" in lp.casefold() for thr in refreshed for lp in thr.open_loops
    )


def test_narrative_extractor_ignores_questions_and_trims_slang_tails(isolated_memory):
    det_q = extract_narrative_deterministic(
        "honestly should I just crash early tonight or squeeze in one more hour of tinkering?"
    )
    assert det_q["threads"] == []

    det_slang = extract_narrative_deterministic(
        "been fried from working on the server migration all week ngl"
    )
    assert any(
        e["name"] == "server migration" and e["kind"] == "project"
        for e in det_slang["entities"]
    )
    det_loop = extract_narrative_deterministic(
        "btw I still gotta figure out whether to renew my lease by Friday, kinda stressing about it"
    )
    assert det_loop["threads"]
    assert all(
        "stressing" not in lp.casefold() for lp in det_loop["threads"][0]["open_loops"]
    )


def test_compound_open_loops_split_and_resolve_independently(isolated_memory):
    extract_and_persist_narrative(
        "owner-a",
        "also I still gotta renew my passport before April and book the Kyoto hotel this week",
    )
    graph = PersonalMemoryGraph()
    threads = graph.list_threads("owner-a", status="active")
    assert threads
    loops = [lp.casefold() for thr in threads for lp in thr.open_loops]
    assert len(loops) == 2
    assert any("passport" in lp for lp in loops)
    assert any("kyoto hotel" in lp for lp in loops)

    # Completing Kyoto hotel must keep the passport open loop active!
    extract_and_persist_narrative(
        "owner-a", "update: I finally finished booking the Kyoto hotel!"
    )
    after = graph.list_threads("owner-a", status="active")
    remaining_loops = [lp.casefold() for thr in after for lp in thr.open_loops]
    assert any("passport" in lp for lp in remaining_loops)
    assert not any("kyoto hotel" in lp for lp in remaining_loops)


def test_narrative_extractor_blocks_secrets_and_off_the_record(isolated_memory):
    stats = extract_and_persist_narrative(
        "owner-a", "My sister Maya gave me password supersecret123"
    )
    assert stats == {"entities": 0, "threads": 0, "resolved": 0}
    stats2 = extract_and_persist_narrative(
        "owner-a", "Off the record, I met with Alex about the lease."
    )
    assert stats2 == {"entities": 0, "threads": 0, "resolved": 0}
    assert PersonalMemoryGraph().list_entities("owner-a") == []


def test_narrative_extractor_merges_llm_json_safely(isolated_memory):
    fake_llm = lambda _prompt: json.dumps(  # noqa: E731
        {
            "entities": [
                {"name": "Dr. Lin", "kind": "person", "summary": "Dentist in Central"}
            ],
            "threads": [
                {
                    "title": "Dental checkup",
                    "summary": "Scheduled semi-annual visit",
                    "open_loops": ["Confirm Thursday 3pm slot with Dr. Lin"],
                }
            ],
        }
    )
    stats = extract_and_persist_narrative(
        "owner-a",
        "Booked a visit at the clinic downtown for later this week to check my molar.",
        llm_ask=fake_llm,
    )
    assert stats["entities"] >= 1
    assert stats["threads"] >= 1
    graph = PersonalMemoryGraph()
    assert any(e.name == "Dr. Lin" for e in graph.list_entities("owner-a"))
    assert any(t.title == "Dental checkup" for t in graph.list_threads("owner-a"))


def test_reflection_loop_consolidates_saves_reflection_and_honors_cooldown(
    isolated_memory,
):
    graph = PersonalMemoryGraph()
    graph.upsert_entity("owner-a", name="Maya", kind="person", summary="Sister in NYC")
    graph.upsert_thread(
        "owner-a",
        title="Curie v2 rollout",
        summary="Upgrading memory and voice pipeline",
        open_loops=["Test voice streaming latency"],
    )

    first = run_owner_reflection("owner-a")
    assert first["ran"] is True
    assert first["reflection_id"] is not None

    # Immediate second call respects cooldown unless forced.
    second = run_owner_reflection("owner-a")
    assert second["ran"] is False
    assert second["reason"] == "cooldown"

    dossier = isolated_memory.build_dossier("owner-a", "Maya Curie rollout")
    assert dossier["recent_reflections"]
    assert "Curie v2 rollout" in dossier["recent_reflections"][0]["summary"]


def test_chat_workflow_injects_personal_dossier_into_prompt(
    isolated_memory, monkeypatch
):
    from agent.chat_workflow import ChatWorkflow

    graph = PersonalMemoryGraph()
    graph.upsert_entity(
        "owner-a", name="Maya", kind="person", summary="User's sister in Austin"
    )
    graph.upsert_thread(
        "owner-a",
        title="Austin visit",
        summary="Planning to visit Maya next month",
        open_loops=["Book flights to Austin"],
    )
    graph.save_reflection(
        "owner-a",
        period="daily",
        summary="User is preparing an upcoming trip to visit Maya in Austin.",
        themes=["Austin visit", "Maya"],
        open_loops=["Book flights to Austin"],
        source_count=2,
    )

    workflow = ChatWorkflow()
    envelope, budgeted_history, memories, abilities, conflicts = (
        workflow._prepare_prompt_context(
            [],
            "Any thoughts on what to pack for visiting Maya?",
            internal_id="owner-a",
            platform="telegram",
            user_profile={},
            turn_analysis=None,
            transition=None,
        )
    )
    prompt = workflow._build_structured_prompt(
        {},
        budgeted_history,
        "Any thoughts on what to pack for visiting Maya?",
        internal_id="owner-a",
        turn_analysis=None,
        context_envelope=envelope,
        adaptive_memories=memories,
        matching_abilities=abilities,
        memory_conflicts=conflicts,
    )
    assert "[PERSONAL CONTEXT — PEOPLE, THREADS & OPEN LOOPS]" in prompt
    assert "Maya" in prompt
    assert "Austin visit" in prompt
    assert "Book flights to Austin" in prompt
