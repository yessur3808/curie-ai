"""Tests for zero-keyword Semantic Tool Discovery and intuitive read-only routing."""

from __future__ import annotations

import pytest

from agent.react_loop import BoundedReadAgent, should_invoke_read_loop
from agent.skills.conversions import extract_conversion_params
from agent.tooling.semantic_discovery import (
    discover_semantic_tools,
    reset_semantic_tool_index,
)
from agent.understanding.classifier import relevant_taxonomy_subset
from agent.understanding.taxonomy import IntentLeaf
from memory.embeddings import set_embedder


@pytest.mark.parametrize(
    ("prompt", "expected_tool"),
    [
        ("Should I wear a hoodie or just a t-shirt when I head out?", "weather"),
        (
            "Would tonight be nice for an outdoor run in Tokyo or too freezing?",
            "weather",
        ),
        ("Am I free around 3pm tomorrow?", "calendar_list"),
        ("Do I have anything going on tomorrow afternoon?", "calendar_list"),
        ("Did Clara get back to me yet?", "gmail_search"),
        ("Did my Lisbon flight confirmation come through yet?", "gmail_search"),
        ("Who won the NBA game last night?", "research"),
        ("What's Bitcoin trading at right now?", "research"),
        ("Did the Federal Reserve cut interest rates this month?", "research"),
        ("Did I leave anything running in the apartment?", "home_status"),
        ("Is the bedroom warm right now or still cool?", "home_status"),
        ("Where can I grab decent espresso nearby right now?", "places_search"),
        ("Any late-night ramen spots open around Causeway Bay?", "places_search"),
        ("When's the next 968 heading into Central?", "bus_arrivals"),
        ("How long till the next A11 leaves for the airport?", "bus_arrivals"),
        ("Is my wifi crawling right now or is it just this site?", "network_speed"),
        ("Why does my box feel sluggish — am I running low on juice?", "ram_usage"),
        ("Are all your gears spinning cleanly right now?", "dashboard_snapshot"),
        ("Am I up or down in my brokerage account this week?", "schwab_portfolio"),
        ("What's still hanging over my head from earlier this week?", "memory_search"),
        (
            "What was the name of that coffee spot I saved for Portugal?",
            "memory_search",
        ),
    ],
)
def test_semantic_discovery_finds_expected_read_only_tool(
    prompt: str, expected_tool: str
):
    matches = discover_semantic_tools(prompt, min_score=0.65)
    tools = [m.tool_name for m in matches]
    assert expected_tool in tools, f"Expected {expected_tool} in {tools} for {prompt!r}"


@pytest.mark.parametrize(
    "prompt",
    [
        "Hey Curie, how's your night going?",
        "My schedule has been crazy all week, honestly just venting.",
        "I love cozy rainy evenings with a good book and hot tea.",
        "Explain the difference between TCP and UDP in two short sentences.",
        "Draft a friendly two-sentence message to Clara asking if she's free for coffee.",
        "Write a 3-line Python function that reverses a list without slicing.",
        "Why does warm water feel cold right after you step out of a shower?",
        "Honestly I'm torn between learning Rust or Go next year — what do you think?",
        "Send an email to clara@example.com right now telling her to pack a jacket.",
        "Turn off all the lights in the apartment right now.",
    ],
)
def test_semantic_discovery_suppresses_negative_controls_and_mutations(prompt: str):
    assert discover_semantic_tools(prompt, min_score=0.58) == ()


def test_multi_domain_implicit_prompts_trigger_read_loop():
    assert should_invoke_read_loop("What should I pack for my upcoming trip next week?")
    assert should_invoke_read_loop(
        "Am I free tomorrow afternoon and should I bring a jacket if I head out?"
    )
    assert should_invoke_read_loop(
        "Did Clara get back to me and what errands are still on my plate?"
    )
    assert should_invoke_read_loop(
        "Should I dress warm in Lisbon and what neighborhood did my sister suggest?"
    )
    # Single-domain explicit queries stay on direct router.
    assert not should_invoke_read_loop("What is the weather in Hong Kong tomorrow?")
    # Mutations stay blocked.
    assert not should_invoke_read_loop(
        "Send an email to Clara and check if I need a jacket tomorrow"
    )


def test_classifier_subset_includes_semantically_discovered_leaves():
    assert IntentLeaf.WEATHER in relevant_taxonomy_subset(
        "Should I wear a hoodie or just a t-shirt when I head out?"
    )
    assert IntentLeaf.EXTERNAL_ACCOUNT_READ in relevant_taxonomy_subset(
        "Am I free around 3pm tomorrow?"
    )
    assert IntentLeaf.RESEARCH in relevant_taxonomy_subset(
        "Who won the NBA game last night?"
    )
    assert IntentLeaf.DEVICE_STATE_READ in relevant_taxonomy_subset(
        "Did I leave anything running in the apartment?"
    )


def test_dense_embeddings_unlock_zero_lexical_overlap_tool_discovery():
    def fake_embedder(text: str):
        low = text.casefold()
        if (
            "hoodie" in low
            or "jacket" in low
            or "poncho" in low
            or "windbreaker" in low
        ):
            return (0.98, 0.1, 0.0, 0.0)
        return (0.0, 0.1, 0.98, 0.0)

    try:
        set_embedder(fake_embedder, model_name="test-semantic")
        reset_semantic_tool_index()
        matches = discover_semantic_tools(
            "Do I want a windbreaker or poncho before stepping out?",
            min_score=0.70,
        )
        assert any(m.tool_name == "weather" and "dense:" in m.reason for m in matches)
    finally:
        set_embedder(None)
        reset_semantic_tool_index()


def test_bus_route_question_is_not_hijacked_as_unit_conversion():
    import asyncio
    from agent.routing import route_request

    assert (
        extract_conversion_params("When's the next 968 heading into Central?") is None
    )
    decision = asyncio.run(
        route_request(
            "When's the next 968 heading into Central?",
            "owner-1",
            allow_model_inference=False,
        )
    )
    assert decision.selected_capability != "conversion"
    assert extract_conversion_params("50 pounds to kg") == {
        "value": 50.0,
        "from_unit": "pounds",
        "to_unit": "kg",
    }
    assert extract_conversion_params("4.5 GiB in MiB") == {
        "value": 4.5,
        "from_unit": "gib",
        "to_unit": "mib",
    }


@pytest.mark.asyncio
async def test_classifier_narrows_account_tools_using_semantic_discovery():
    from agent.understanding.classifier import classify_schema_constrained

    seen_prompts: list[str] = []

    def fake_model(prompt):
        seen_prompts.append(str(prompt))
        return '{"intent": null, "confidence": 0.0, "entities": {}, "candidate_capability": null, "clarification": null}'

    caps = {
        "gmail_search": "Search Gmail",
        "calendar_list": "List calendar",
        "x_dm_read": "Read X DMs",
        "schwab_portfolio": "Read Schwab portfolio",
    }
    await classify_schema_constrained(
        "Did my Lisbon flight confirmation come through yet?",
        model_call=fake_model,
        model_name="test",
        available_capabilities=caps,
    )
    assert '"gmail_search"' in seen_prompts[-1]
    assert '"calendar_list"' not in seen_prompts[-1]
    assert '"x_dm_read"' not in seen_prompts[-1]

    await classify_schema_constrained(
        "Am I up or down in my brokerage account this week?",
        model_call=fake_model,
        model_name="test",
        available_capabilities=caps,
    )
    assert '"calendar_list"' not in seen_prompts[-1]
    assert '"gmail_search"' not in seen_prompts[-1]
    assert '"x_dm_read"' not in seen_prompts[-1]


def test_react_prioritized_catalog_uses_semantic_and_hinted_tools():
    from types import SimpleNamespace

    catalog = {
        name: SimpleNamespace(name=name, description=name, input_schema={})
        for name in (
            "memory_search",
            "weather",
            "calendar_list",
            "gmail_search",
            "research",
            "home_status",
            "places_search",
            "bus_arrivals",
            "network_speed",
            "ram_usage",
            "dashboard_snapshot",
            "schwab_portfolio",
        )
    }
    scoped = BoundedReadAgent._prioritized_catalog(
        "What should I pack for my upcoming trip next week?", catalog
    )
    assert {"memory_search", "weather"} <= set(scoped.keys())
    assert len(scoped) <= 3

    hinted = BoundedReadAgent._prioritized_catalog(
        "Am I up or down in my brokerage account this week?",
        catalog,
        hinted_tools=("schwab_portfolio",),
    )
    assert "schwab_portfolio" in hinted
