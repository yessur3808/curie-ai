"""Tests for proactive ranking, open-loop dedupe, naturalization, live weather refresh, and daily reflection backfill."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from memory import local_store
from memory.adaptive import record_memories
from memory.embeddings import set_embedder
from memory.personal_graph import PersonalMemoryGraph
from memory.reflection import run_owner_reflection
from services.proactive_loops import (
    build_cross_signal_candidates,
    build_open_loop_candidates,
    is_open_loop_on_cooldown,
    mark_open_loop_checked_in,
    naturalize_proactive_candidate,
)
from services.proactive_messaging import ProactiveMessagingService
from services.proactive_policy import rank_candidates


def test_open_loop_and_cross_signal_candidates_pass_policy_ranking_and_opportunity_only():
    owner = "owner-proactive-rank"
    graph = PersonalMemoryGraph()
    thr = graph.upsert_thread(
        owner,
        title="Dentist Switch",
        open_loops=["Confirm Wednesday appointment with Dr. O'Brien"],
    )
    assert thr is not None

    # Age the thread 24h in the past so it enters the 12h–14d follow-up window.
    past = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    with local_store._LOCK, local_store._managed_connection() as conn:
        conn.execute(
            "UPDATE memory_threads SET last_active_at=? WHERE owner_id=? AND thread_id=?",
            (past, owner, thr.thread_id),
        )

    profile = {
        "proactive_messaging_enabled": True,
        "proactive_categories": ["help", "assist", "ease", "fun", "companion"],
    }
    open_loops = build_open_loop_candidates(owner, profile)
    assert len(open_loops) == 1
    assert open_loops[0]["reason"]
    assert open_loops[0]["topic"]
    assert open_loops[0]["evidence"]

    cross = build_cross_signal_candidates(
        owner,
        profile,
        weather_summary="Red rainstorm warning and thunderstorm",
        calendar_events=[{"title": "Airport flight to Lisbon"}],
    )
    assert len(cross) == 1
    assert cross[0]["reason"]
    assert cross[0]["topic"]
    assert len(cross[0]["evidence"]) == 2

    ranked = rank_candidates([*open_loops, *cross], profile)
    assert len(ranked) == 2
    assert ranked[0]["kind"] == "cross_signal_weather"
    assert ranked[1]["kind"] == "open_loop"
    assert ranked[1]["thread_id"] == thr.thread_id
    assert ranked[1]["open_loop"] == "Confirm Wednesday appointment with Dr. O'Brien"


def test_open_loop_check_in_cooldown_prevents_nagging():
    owner = "owner-proactive-dedupe"
    graph = PersonalMemoryGraph()
    thr = graph.upsert_thread(
        owner,
        title="Lisbon Trip",
        open_loops=["Book hotel in Lisbon", "Buy travel insurance"],
    )
    assert thr is not None

    now = datetime.now(timezone.utc)
    past = (now - timedelta(hours=30)).isoformat()
    with local_store._LOCK, local_store._managed_connection() as conn:
        conn.execute(
            "UPDATE memory_threads SET last_active_at=? WHERE owner_id=? AND thread_id=?",
            (past, owner, thr.thread_id),
        )

    profile = {}
    with (
        patch("memory.UserManager.get_user_profile", return_value=profile),
        patch(
            "memory.UserManager.update_user_profile",
            side_effect=lambda _oid, upd: profile.update(upd),
        ),
    ):
        mark_open_loop_checked_in(owner, thr.thread_id, "Book hotel in Lisbon", now=now)

    assert is_open_loop_on_cooldown(
        profile, thr.thread_id, "Book hotel in Lisbon", now=now + timedelta(hours=10)
    )
    assert not is_open_loop_on_cooldown(
        profile, thr.thread_id, "Book hotel in Lisbon", now=now + timedelta(hours=80)
    )

    # Next candidate run skips "Book hotel in Lisbon" and picks the second loop.
    candidates = build_open_loop_candidates(
        owner, profile, now=now + timedelta(hours=1)
    )
    assert len(candidates) == 1
    assert candidates[0]["open_loop"] == "Buy travel insurance"


def test_naturalize_proactive_candidate_rewrites_warmly_and_blocks_sensory_claims():
    candidate = {
        "kind": "open_loop",
        "reason": "Active open loop in Dentist Switch",
        "message": "Quick check-in on Dentist Switch: how did it go with Dr. O'Brien?",
    }
    warm = naturalize_proactive_candidate(
        candidate,
        {"preferred_name": "Alex"},
        llm_ask=lambda _p: "Hey Alex, how did things go with Dr. O'Brien?",
    )
    assert warm == "Hey Alex, how did things go with Dr. O'Brien?"

    # Unsupported sensory claim ("I saw your mood looks...") must fall back safely.
    guarded = naturalize_proactive_candidate(
        candidate,
        {"preferred_name": "Alex"},
        llm_ask=lambda _p: "I noticed your mood looks stressed about Dr. O'Brien.",
    )
    assert guarded == candidate["message"]


def test_reflection_backfills_dense_embeddings_idempotently():
    owner = "owner-reflect-emb"
    calls = 0

    def _fake_embed(text: str):
        nonlocal calls
        calls += 1
        return (0.6, 0.8, 0.0, 0.0)

    record_memories(
        owner,
        {"favorite_drink": "ceremonial matcha", "city": "Lyon"},
        evidence="I live in Lyon and drink ceremonial matcha",
        source="explicit_user_statement",
    )

    set_embedder(_fake_embed, model_name="test-emb-v1")
    try:
        res1 = run_owner_reflection(owner, force=True)
        assert res1["ran"] is True
        assert res1["embeddings_indexed"] >= 2
        first_calls = calls

        # Second forced run skips already-indexed records with identical text hash.
        res2 = run_owner_reflection(owner, force=True)
        assert res2["ran"] is True
        assert res2["embeddings_indexed"] == 0
        assert calls == first_calls
    finally:
        set_embedder(None)


def test_proactive_service_refreshes_live_weather_for_outdoor_calendar_event():
    owner = "owner-proactive-wx"
    svc = ProactiveMessagingService(workflow=MagicMock(), connectors={})
    profile = {
        "location": "Hong Kong",
        "timezone": "Asia/Hong_Kong",
        "proactive_messaging_enabled": True,
        "proactive_opportunity_only": True,
        "proactive_predictions_enabled": False,
        "proactive_quiet_hours": {"start": 0, "end": 0},
        "proactive_categories": ["help", "assist", "ease", "fun", "companion"],
    }

    with (
        patch("memory.UserManager.get_user_profile", return_value=profile),
        patch(
            "connectors.google_oauth.calendar_list_events",
            new=AsyncMock(return_value=[{"title": "Morning hike at Dragon's Back"}]),
        ),
        patch(
            "utils.weather.get_weather",
            new=AsyncMock(
                return_value={
                    "condition": "Severe thunderstorm and heavy rainstorm warning"
                }
            ),
        ),
    ):
        msg = asyncio.run(svc._generate_proactive_message(owner, "telegram"))

    assert "Dragon's Back" in msg
    assert "rainstorm" in msg.lower() or "weather" in msg.lower()
