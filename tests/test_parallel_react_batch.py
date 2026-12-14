"""Tests for parallel batch tool execution in BoundedReadAgent."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from agent.react_loop import BoundedReadAgent, _extract_tool_calls
from agent.tooling.contracts import ToolContext, ToolResult


def _make_cap(name: str, *, read_only: bool = True):
    return SimpleNamespace(
        name=name,
        read_only=read_only,
        risk="read_only" if read_only else "mutating",
        description=f"Tool {name}",
        input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
    )


def test_extract_tool_calls_accepts_single_and_batch_shapes():
    assert _extract_tool_calls(
        {"action": "tool", "tool": "weather", "arguments": {"query": "Lisbon"}}
    ) == [("weather", {"query": "Lisbon"})]

    assert _extract_tool_calls(
        {
            "action": "tools",
            "calls": [
                {"tool": "weather", "arguments": {"query": "Lisbon"}},
                {"tool": "memory_search", "arguments": {"query": "Clara"}},
            ],
        }
    ) == [
        ("weather", {"query": "Lisbon"}),
        ("memory_search", {"query": "Clara"}),
    ]

    assert _extract_tool_calls(
        {
            "action": "batch",
            "tools": [
                {"name": "reminder_list", "args": {}},
                {"name": "memory_search", "args": {"query": "license"}},
            ],
        }
    ) == [
        ("reminder_list", {}),
        ("memory_search", {"query": "license"}),
    ]

    assert _extract_tool_calls({"action": "final", "answer": "done"}) is None


@pytest.mark.asyncio
async def test_parallel_batch_runs_concurrently_and_preserves_order():
    active_count = 0
    max_concurrent = 0
    completed_order: list[str] = []

    class ConcurrentRegistry:
        def all(self):
            return [_make_cap("weather"), _make_cap("memory_search")]

        async def execute(self, tool_name, arguments, ctx):
            nonlocal active_count, max_concurrent
            active_count += 1
            max_concurrent = max(max_concurrent, active_count)
            try:
                # Make first tool slower than second to prove deterministic ordering.
                await asyncio.sleep(0.12 if tool_name == "weather" else 0.06)
                completed_order.append(tool_name)
                if tool_name == "weather":
                    return ToolResult(text="Lisbon: Clear sky, 14°C.")
                return ToolResult(text="Clara is your sister; renew license Thursday.")
            finally:
                active_count -= 1

    turns = iter(
        [
            json.dumps(
                {
                    "action": "tools",
                    "calls": [
                        {
                            "tool": "weather",
                            "arguments": {"query": "weather in Lisbon"},
                        },
                        {
                            "tool": "memory_search",
                            "arguments": {"query": "Clara license"},
                        },
                    ],
                }
            ),
            json.dumps(
                {
                    "action": "final",
                    "answer": "Lisbon is 14°C and clear; renew your license by Thursday.",
                }
            ),
        ]
    )

    agent = BoundedReadAgent(
        ConcurrentRegistry(), max_steps=4, llm_ask=lambda _p: next(turns)
    )
    ctx = ToolContext(internal_id="owner-par", platform="slack")

    t0 = time.perf_counter()
    res = await agent.run("check Lisbon weather and what I said about Clara", ctx)
    elapsed = time.perf_counter() - t0

    assert res.handled is True
    assert res.reason == "completed"
    assert res.planner_turns == 2
    assert res.parallel_batches == 1
    assert max_concurrent == 2
    # Elapsed should be ~0.12s (concurrent), well below sequential 0.18s.
    assert elapsed < 0.175
    # Second tool finished first, yet trace/evidence preserve requested batch order.
    assert completed_order == ["memory_search", "weather"]
    assert [s.tool for s in res.steps] == ["weather", "memory_search"]
    assert [e["id"] for e in res.evidence] == [
        "react-step-1-1-weather",
        "react-step-1-2-memory_search",
    ]


@pytest.mark.asyncio
async def test_mixed_batch_blocks_mutating_tool_while_running_reads_in_parallel():
    executed: list[str] = []

    class MixedRegistry:
        def all(self):
            return [
                _make_cap("weather", read_only=True),
                _make_cap("memory_search", read_only=True),
                _make_cap("gmail_send", read_only=False),
            ]

        async def execute(self, tool_name, arguments, ctx):
            assert tool_name != "gmail_send", "Mutating tool must never run!"
            executed.append(tool_name)
            return ToolResult(text=f"ok:{tool_name}")

    seen_prompts: list[str] = []
    turns = iter(
        [
            json.dumps(
                {
                    "action": "tools",
                    "calls": [
                        {"tool": "weather", "arguments": {"query": "weather in Tokyo"}},
                        {"tool": "gmail_send", "arguments": {"recipient": "x@y.com"}},
                        {"tool": "memory_search", "arguments": {"query": "Tokyo"}},
                    ],
                }
            ),
            json.dumps(
                {"action": "final", "answer": "Tokyo weather and memory gathered."}
            ),
        ]
    )

    def ask(prompt: str) -> str:
        seen_prompts.append(prompt)
        return next(turns)

    agent = BoundedReadAgent(MixedRegistry(), max_steps=4, llm_ask=ask)
    res = await agent.run(
        "check Tokyo weather and my notes", ToolContext(internal_id="owner-sec")
    )

    assert res.handled is True
    assert res.parallel_batches == 1
    assert executed == ["weather", "memory_search"]
    assert "tool_not_allowed_in_read_loop" in seen_prompts[1]


@pytest.mark.asyncio
async def test_batch_deduplication_exception_and_timeout_isolation():
    calls: list[tuple[str, dict]] = []

    class FlakyRegistry:
        def all(self):
            return [
                _make_cap("weather"),
                _make_cap("memory_search"),
                _make_cap("reminder_list"),
            ]

        async def execute(self, tool_name, arguments, ctx):
            calls.append((tool_name, dict(arguments)))
            if tool_name == "weather":
                await asyncio.sleep(0.25)  # triggers timeout
                return ToolResult(text="too late")
            if tool_name == "reminder_list":
                raise RuntimeError("reminder store unavailable")
            return ToolResult(text="Memory: dentist next Tuesday")

    seen_prompts: list[str] = []
    turns = iter(
        [
            json.dumps(
                {
                    "action": "tools",
                    "calls": [
                        {"tool": "memory_search", "arguments": {"query": "dentist"}},
                        {
                            "tool": "memory_search",
                            "arguments": {"query": "dentist"},
                        },  # dup
                        {
                            "tool": "weather",
                            "arguments": {"query": "weather in Lisbon"},
                        },
                        {"tool": "reminder_list", "arguments": {}},
                    ],
                }
            ),
            json.dumps(
                {"action": "final", "answer": "Your memory shows dentist next Tuesday."}
            ),
        ]
    )

    def ask(prompt: str) -> str:
        seen_prompts.append(prompt)
        return next(turns)

    agent = BoundedReadAgent(
        FlakyRegistry(),
        max_steps=4,
        tool_timeout_seconds=0.05,
        llm_ask=ask,
    )
    res = await agent.run(
        "check reminders weather and dentist notes", ToolContext(internal_id="o1")
    )

    assert res.handled is True
    assert res.parallel_batches == 1
    # Duplicate memory_search was skipped before execution.
    assert len(calls) == 3
    assert "duplicate_tool_call_skipped" in seen_prompts[1]
    assert "TimeoutError" in seen_prompts[1]
    assert "RuntimeError: reminder store unavailable" in seen_prompts[1]
    # Successful sibling still produced verified evidence.
    assert len(res.evidence) == 1
    assert res.evidence[0]["outcome"]["capabilities"] == ["memory_search"]


@pytest.mark.asyncio
async def test_batch_respects_max_steps_and_still_allows_final_synthesis():
    executed: list[str] = []

    class BudgetRegistry:
        def all(self):
            return [
                _make_cap("weather"),
                _make_cap("memory_search"),
                _make_cap("reminder_list"),
            ]

        async def execute(self, tool_name, arguments, ctx):
            executed.append(tool_name)
            return ToolResult(text=f"data:{tool_name}")

    seen_prompts: list[str] = []
    turns = iter(
        [
            json.dumps(
                {
                    "action": "tools",
                    "calls": [
                        {"tool": "weather", "arguments": {"query": "weather in Oslo"}},
                        {"tool": "memory_search", "arguments": {"query": "Oslo"}},
                        {"tool": "reminder_list", "arguments": {}},
                    ],
                }
            ),
            json.dumps(
                {"action": "final", "answer": "Synthesized from 2 capped calls."}
            ),
        ]
    )

    def ask(prompt: str) -> str:
        seen_prompts.append(prompt)
        return next(turns)

    agent = BoundedReadAgent(BudgetRegistry(), max_steps=2, llm_ask=ask)
    res = await agent.run(
        "check weather, notes, and reminders for Oslo", ToolContext(internal_id="o2")
    )

    assert res.handled is True
    assert res.reason == "completed"
    assert executed == ["weather", "memory_search"]
    assert "batch_budget_exceeded" in seen_prompts[1]
    assert "Remaining tool steps: 0" in seen_prompts[1]
