"""Wave C tests: bounded read-only ReAct loop, open-loop/cross-signal proactivity, and multimodal memory."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from agent.react_loop import BoundedReadAgent, should_invoke_read_loop
from agent.tooling.contracts import ToolContext, ToolResult
from agent.tooling.memory_tool import MemorySearchTool
from agent.tooling.registry import get_runtime_registry
from memory import local_store
from memory.personal_graph import PersonalMemoryGraph
from memory.service import MemoryService, MemoryTier, SQLiteMemoryRepository
from services.media_ingestion import (
    record_multimodal_memory,
    record_multimodal_memory_from_prompt,
)
from services.proactive_loops import (
    best_engagement_hours,
    build_cross_signal_candidates,
    build_open_loop_candidates,
    engagement_weight_for_hour,
)


@pytest.fixture()
def isolated_wave_c(tmp_path, monkeypatch):
    monkeypatch.setattr(local_store, "_PATH", tmp_path / "wave_c.sqlite3")
    monkeypatch.setenv("CURIE_RUNTIME_KERNEL", "off")
    local_store._PYTHON_SCHEMA_READY.clear()
    local_store._NATIVE_SCHEMA_READY.clear()
    service = MemoryService(SQLiteMemoryRepository())
    monkeypatch.setattr("memory.service.get_memory_service", lambda: service)
    return service


def test_should_invoke_read_loop_only_for_multi_domain_reads():
    assert should_invoke_read_loop(
        "Check my calendar tomorrow and Hong Kong weather and see how my Schwab portfolio did"
    )
    assert should_invoke_read_loop(
        "Remember what I told you about Maya and check my reminders for tomorrow"
    )
    # Single-domain stays on direct fast router.
    assert not should_invoke_read_loop("What is the weather in Hong Kong tomorrow?")
    # Mutating actions must NEVER enter the read loop.
    assert not should_invoke_read_loop(
        "Check my calendar tomorrow and send an email to Alex about the weather"
    )
    assert not should_invoke_read_loop(
        "Check weather and turn off the bedroom light for me"
    )


def test_casual_current_events_and_weather_slang_route_to_live_tools():
    from agent.intent_router import classify_request

    news_req = classify_request(
        "any big AI news or model releases happening lately? give me the tl;dr"
    )
    assert news_req is not None and news_req.action == "research"

    pour_req = classify_request("is it gonna pour in Tokyo tonight?")
    assert pour_req is not None and pour_req.action == "weather"

    # Plain casual greeting must NOT false-trigger live news search.
    greeting_req = classify_request("yo curie what's going on tonight?")
    assert greeting_req is None or greeting_req.action != "research"


def test_remind_me_memory_questions_do_not_trigger_alarm_clarification():
    from agent.skills.scheduler import is_reminder_query, parse_reminder_request

    assert not is_reminder_query("remind me who I grabbed lunch with earlier?")
    assert parse_reminder_request("remind me what I said about Maya?") is None
    assert is_reminder_query("remind me in 2 hours to stretch my back")


def test_time_and_data_unit_conversions_work():
    from utils.units import convert_unit

    res = convert_unit(2.5, "hours", "seconds")
    assert res is not None and res["converted_value"] == 9000.0
    data_res = convert_unit(2.0, "gib", "mib")
    assert data_res is not None and data_res["converted_value"] == 2048.0


@pytest.mark.security
@pytest.mark.asyncio
async def test_memory_search_tool_is_registered_and_owner_scoped(isolated_wave_c):
    cap = get_runtime_registry().get("memory_search")
    assert cap is not None
    assert cap.read_only is True

    isolated_wave_c.remember(
        "owner-1",
        canonical_subject="receipt_dinner.jpg",
        predicate="attachment_image",
        value="[image: receipt_dinner.jpg] Sushi dinner receipt for HKD 640",
        type="episode",
        tier=MemoryTier.EPISODIC,
        source="multimodal_attachment",
    )
    tool = MemorySearchTool()
    ctx_owner = ToolContext(internal_id="owner-1", platform="telegram")
    res = await tool.execute({"query": "sushi receipt"}, ctx_owner)
    assert "640" in res.text

    ctx_other = ToolContext(internal_id="owner-2", platform="telegram")
    res_other = await tool.execute({"query": "sushi receipt"}, ctx_other)
    assert "640" not in res_other.text


@pytest.mark.security
@pytest.mark.asyncio
async def test_bounded_read_agent_executes_read_tools_and_blocks_mutations():
    calls = []

    class FakeRegistry:
        def all(self):
            return [
                SimpleNamespace(
                    name="weather",
                    read_only=True,
                    risk="read_only",
                    description="Check live weather",
                    input_schema={"type": "object"},
                ),
                SimpleNamespace(
                    name="memory_search",
                    read_only=True,
                    risk="read_only",
                    description="Search personal memory",
                    input_schema={"type": "object"},
                ),
                SimpleNamespace(
                    name="gmail_send",
                    read_only=False,
                    risk="mutating",
                    description="Send email",
                    input_schema={"type": "object"},
                ),
            ]

        async def execute(self, tool_name, arguments, ctx):
            calls.append((tool_name, dict(arguments)))
            if tool_name == "weather":
                return ToolResult(text="Hong Kong: 26C, heavy rain later.")
            if tool_name == "memory_search":
                return ToolResult(text="Active thread: hike with Maya.")
            raise AssertionError(f"Mutating tool {tool_name} must never be invoked!")

    scripted_turns = iter(
        [
            json.dumps(
                {
                    "action": "tool",
                    "tool": "gmail_send",
                    "arguments": {"recipient": "a@b.com"},
                }
            ),
            json.dumps(
                {
                    "action": "tool",
                    "tool": "weather",
                    "arguments": {"query": "Hong Kong"},
                }
            ),
            json.dumps(
                {
                    "action": "tool",
                    "tool": "memory_search",
                    "arguments": {"query": "Maya hike"},
                }
            ),
            json.dumps(
                {
                    "action": "final",
                    "answer": "Heavy rain is forecast in Hong Kong, so consider moving your hike with Maya indoors.",
                }
            ),
        ]
    )

    agent = BoundedReadAgent(
        FakeRegistry(), max_steps=4, llm_ask=lambda _prompt: next(scripted_turns)
    )
    assert "gmail_send" not in agent.read_only_catalog()
    ctx = ToolContext(internal_id="owner-1", platform="telegram")
    result = await agent.run("Check weather and what I planned with Maya", ctx)
    assert result.handled is True
    assert "Heavy rain" in result.answer
    assert [c[0] for c in calls] == ["weather", "memory_search"]
    assert len(result.evidence) == 2


def test_open_loop_cross_signal_and_adaptive_engagement_proactivity(isolated_wave_c):
    graph = PersonalMemoryGraph()
    thr = graph.upsert_thread(
        "owner-1",
        title="Lease renewal",
        summary="Deciding on apartment lease",
        open_loops=["decide on the lease renewal by Friday"],
    )
    inv = graph.upsert_thread(
        "owner-1",
        title="Schwab tech rebalance",
        summary="Watching NVDA allocation",
        open_loops=["review tech weight"],
    )
    assert thr is not None and inv is not None

    # Just-created thread is too fresh for an immediate follow-up.
    too_soon = build_open_loop_candidates(
        "owner-1", {}, now=datetime.now(timezone.utc) + timedelta(minutes=10)
    )
    assert too_soon == []

    # Aged 24 hours -> generates a grounded open-loop follow-up!
    aged = build_open_loop_candidates(
        "owner-1",
        {"proactive_avoid_topics": ["schwab"]},
        now=datetime.now(timezone.utc) + timedelta(hours=24),
    )
    assert len(aged) == 1
    assert aged[0]["kind"] == "open_loop"
    assert "lease" in aged[0]["message"].casefold()

    # Cross-signal: severe weather + outdoor calendar event + portfolio thread!
    signals = build_cross_signal_candidates(
        "owner-1",
        {},
        weather_summary="Amber Rainstorm Warning and heavy rain across Hong Kong",
        calendar_events=[
            {"title": "Dragon's Back hike with Maya", "location": "Shek O"}
        ],
        portfolio_note="NVDA moved +5.2% today.",
    )
    kinds = {s["kind"] for s in signals}
    assert "cross_signal_weather" in kinds
    assert "cross_signal_portfolio" in kinds

    # Adaptive engagement timing favors owner's active evening window.
    profile = {"engagement_hours_hist": {"20": 10, "21": 12, "9": 1}}
    assert engagement_weight_for_hour(profile, 21) > engagement_weight_for_hour(
        profile, 4
    )
    assert best_engagement_hours(profile, top_n=2) == [21, 20]


def test_multimodal_memory_indexes_photos_docs_and_voice_notes(isolated_wave_c):
    assert (
        record_multimodal_memory(
            "owner-1",
            kind="image",
            filename="wine_label.jpg",
            content_summary="2019 Barolo Nebbiolo bottle from Piedmont recommended by Alex",
            user_request="Save this wine for our dinner next week",
            source_channel="telegram",
        )
        is True
    )
    # Secrets and off-the-record attachments are blocked.
    assert (
        record_multimodal_memory(
            "owner-1",
            kind="image",
            filename="card.jpg",
            content_summary="Credit card number and password reset pin",
        )
        is False
    )

    prompt_text = (
        "Remind me what this memo said\n\n"
        "[ATTACHMENT METADATA]\n{}\n[END ATTACHMENT METADATA]\n"
        "[VOICE NOTE TRANSCRIPT; reference: walk_memo.ogg]\n"
        "Need to book train tickets to Kyoto before Tuesday.\n"
        "[END VOICE NOTE TRANSCRIPT]"
    )
    assert (
        record_multimodal_memory_from_prompt(
            "owner-1", prompt_text, source_channel="whatsapp"
        )
        == 1
    )

    matches = isolated_wave_c.search_fulltext("owner-1", "Barolo Piedmont wine")
    assert any("Barolo" in str(rec.value) for rec in matches)
    voice_matches = isolated_wave_c.search_fulltext("owner-1", "Kyoto train tickets")
    assert any("Kyoto" in str(rec.value) for rec in voice_matches)
    graph = PersonalMemoryGraph()
    assert any(e.name == "Alex" for e in graph.list_entities("owner-1"))
