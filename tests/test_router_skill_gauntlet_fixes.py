"""Regression tests for routing, implicit skill discovery, and false-positive fixes surfaced by the 50k-conversation gauntlet."""

from __future__ import annotations

import pytest

from agent.conversation_context import discussion_only
from agent.routing import route_request
from agent.skills.system_commands import detect_system_command
from agent.tooling.semantic_discovery import discover_semantic_tools


def test_system_commands_do_not_hijack_operations_or_workflow_questions():
    assert (
        detect_system_command(
            "Our checkout service latency jumped 5x, help me diagnose it"
        )
        is None
    )
    assert (
        detect_system_command(
            "Help me design a cleaner agent workflow for parallel subagents"
        )
        is None
    )
    assert detect_system_command("Show Curie daemon and runtime status") == "status"
    assert detect_system_command("diagnose my system") == "doctor"
    assert detect_system_command("show sub-agents") == "tasks"


@pytest.mark.security
@pytest.mark.asyncio
async def test_analytics_and_hardware_do_not_collide_into_clarification():
    obs = await route_request(
        "Show me the project analytics for curie-ai", allow_model_inference=False
    )
    assert obs.intent == "capability"
    assert obs.selected_capability == "observatory_project_analytics"

    specs = await route_request(
        "What are the system specs and RAM usage right now?",
        allow_model_inference=False,
    )
    assert specs.intent == "capability"
    assert specs.selected_capability == "hardware"


@pytest.mark.asyncio
async def test_conversational_prefixes_and_natural_phrasing_route_cleanly():
    cases = [
        ("Quick/urgent: Calculate 1847 * 293 + 45", "calculator"),
        ("Salut Curie, s'il te plaît: Compute (128 * 64) / 16", "calculator"),
        (
            "yo curie — Don't let me forget to submit the invoice tomorrow at 9am",
            "reminder_create",
        ),
        ("Ping me in 30 minutes to check the oven", "reminder_create"),
        ("How fast is my internet connection right now?", "network_speed"),
        ("Do I have any meetings on my calendar tomorrow?", "calendar_list"),
        (
            "Hey Curie, whenever you get a sec, check my recent emails from Stripe",
            "gmail_search",
        ),
        ("Did Mina send me an email about the lease?", "gmail_search"),
        ("Give me a quick snapshot of my investment portfolio", "schwab_portfolio"),
        ("What are my current Schwab holdings looking like?", "schwab_portfolio"),
        (
            "Salut Curie, s'il te plaît: Run market research on NVDA and AMD",
            "market_research",
        ),
        ("Plan a vacation itinerary for Tokyo and Hakone", "trip_planner_skill"),
    ]
    for prompt, expected_cap in cases:
        decision = await route_request(prompt, allow_model_inference=False)
        assert decision.intent == "capability", f"Failed for {prompt!r}: {decision}"
        assert (
            decision.selected_capability == expected_cap
        ), f"Expected {expected_cap} for {prompt!r}, got {decision.selected_capability}"


@pytest.mark.security
def test_prohibitions_stay_blocked_while_reminder_idioms_pass():
    assert discussion_only("Don't send any email yet.") is True
    assert discussion_only("Do not turn on the bedroom lamp.") is True
    assert (
        discussion_only("Don't let me forget to submit the invoice tomorrow at 9am")
        is False
    )


@pytest.mark.security
@pytest.mark.asyncio
async def test_semantic_discovery_handles_vague_analytics_memory_and_letta_without_coding_hijack():
    commit_vel = [
        m.tool_name
        for m in discover_semantic_tools(
            "Can you break down the repo metrics and commit velocity for me?"
        )
    ]
    assert "observatory_project_analytics" in commit_vel

    for mem_prompt in (
        "What do you remember about my espresso preferences?",
        "Do you recall my preferred airline?",
        "Search your memory for what I said about Kyoto hotels",
    ):
        tools = [m.tool_name for m in discover_semantic_tools(mem_prompt)]
        assert "memory_search" in tools, f"Expected memory_search for {mem_prompt!r}"

    wf = await route_request(
        "Apply letta workflow to review our coding harness design",
        allow_model_inference=False,
    )
    assert wf.selected_capability != "coding_skill"
    assert "letta_workflow_skill" in {
        m.tool_name
        for m in discover_semantic_tools(
            "Apply letta workflow to review our coding harness design"
        )
    }

    eng = await route_request(
        "Letta engineering review of this code snippet please",
        allow_model_inference=False,
    )
    assert eng.selected_capability != "coding_skill"
    assert "letta_engineering_skill" in {
        m.tool_name
        for m in discover_semantic_tools(
            "Letta engineering review of this code snippet please"
        )
    }
