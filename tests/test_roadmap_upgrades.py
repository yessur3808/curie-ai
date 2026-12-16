"""Tests for roadmap items #2 (calculator + selective thinking), #3 (security & concurrency), and #4 (voice/Slack/Signal UX)."""

from __future__ import annotations

import asyncio
import importlib
from collections import OrderedDict
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

# ── #2A: Deterministic Math & Elapsed-Time Calculator ──────────────────────


@pytest.mark.security
class TestDeterministicCalculator:
    def test_multi_shift_elapsed_time_exact(self):
        from agent.tooling.math_tool import solve_deterministic_math

        prompt = (
            "I worked from 9:15am to 11:40am, took a break, then worked "
            "1:20pm to 4:05pm. How many total hours and minutes did I work?"
        )
        res = solve_deterministic_math(prompt)
        assert res is not None
        assert res["kind"] == "elapsed_time"
        assert res["total_minutes"] == 310
        assert "5 hours and 10 minutes" in res["text"]

    def test_overnight_clock_range(self):
        from agent.tooling.math_tool import solve_deterministic_math

        res = solve_deterministic_math("How long is 10:30pm to 2:15am?")
        assert res is not None
        assert res["total_minutes"] == 225
        assert "3 hours and 45 minutes" in res["text"]

    def test_duration_sum(self):
        from agent.tooling.math_tool import solve_deterministic_math

        res = solve_deterministic_math("2h 25m + 1h 45m")
        assert res is not None
        assert res["kind"] == "duration_sum"
        assert res["total_minutes"] == 250
        assert "4 hours and 10 minutes" in res["text"]

    def test_percentage_tip_and_discount(self):
        from agent.tooling.math_tool import solve_deterministic_math

        tip = solve_deterministic_math("What is 18% tip on $64.50?")
        assert tip is not None
        assert tip["kind"] == "percentage"
        assert "11.61" in tip["text"]
        assert "76.11" in tip["text"]

        off = solve_deterministic_math("20% off 85")
        assert off is not None
        assert "68" in off["text"]

        pct = solve_deterministic_math("15% of 240")
        assert pct is not None
        assert "36" in pct["text"]

    def test_pure_arithmetic_and_safety_guards(self):
        from agent.tooling.math_tool import solve_deterministic_math

        arith = solve_deterministic_math("17 * 24 + 89")
        assert arith is not None
        assert arith["value"] == 497

        fn = solve_deterministic_math("sqrt(144) + 3^2")
        assert fn is not None
        assert fn["value"] == 21

        # Reject exponent DoS, code injection, bare numbers, and non-math domains
        assert solve_deterministic_math("2 ** 999999") is None
        assert solve_deterministic_math("__import__('os').system('id')") is None
        assert solve_deterministic_math("42") is None
        assert solve_deterministic_math("Write a python function for 2 + 2") is None
        assert solve_deterministic_math("Convert 100 USD to EUR") is None
        assert solve_deterministic_math("Remind me from 9:15am to 11:40am") is None

    def test_intent_router_and_registry_execution(self):
        from agent.intent_router import classify_request
        from agent.tooling.contracts import ToolContext
        from agent.tooling.registry import get_runtime_registry

        prompt = "I worked 9:15am to 11:40am and 1:20pm to 4:05pm, how long?"
        routed = classify_request(prompt)
        assert routed is not None
        assert routed.action == "calculator"

        registry = get_runtime_registry()
        defn = registry.get("calculator")
        assert defn.risk == "read_only"
        ctx = ToolContext(
            internal_id="owner-1",
            profile={},
            platform="api",
        )
        t0 = time.perf_counter()
        result = asyncio.run(defn.executor.execute({"query": prompt}, ctx))
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert "5 hours and 10 minutes" in result.text
        assert elapsed_ms < 100.0

    def test_compound_understanding_keeps_multi_shift_calculator_whole(self):
        from agent.kernel.understanding import analyze_turn

        prompt = (
            "I worked from 9:15am to 11:40am, took a break, then worked "
            "1:20pm to 4:05pm. How many total hours and minutes did I work?"
        )
        analysis = analyze_turn(prompt, prompt, owner_id="owner-calc-1", platform="api")
        assert len(analysis.operational_decisions) == 1
        assert analysis.operational_decisions[0].selected_capability == "calculator"


# ── #2B: Selective Per-Turn Thinking & Logits Budget ───────────────────────


class TestSelectiveThinking:
    def test_mode_resolution_and_role_gating(self, monkeypatch):
        from llm.chat_prompt import ChatPrompt
        from llm.manager import _should_enable_thinking_for_turn, _thinking_mode

        monkeypatch.delenv("LLM_THINKING_MODE", raising=False)
        monkeypatch.setenv("LLM_DISABLE_THINKING", "true")
        assert _thinking_mode() == "off"
        assert _should_enable_thinking_for_turn("reasoning", "hi") is False

        monkeypatch.setenv("LLM_THINKING_MODE", "selective")
        assert _thinking_mode() == "selective"
        assert _should_enable_thinking_for_turn("general", "hi") is False
        assert _should_enable_thinking_for_turn("fast", "hi") is False
        assert _should_enable_thinking_for_turn("critic", "hi") is False
        assert _should_enable_thinking_for_turn("coding", "hi") is False
        assert _should_enable_thinking_for_turn("reasoning", "hi") is True
        assert _should_enable_thinking_for_turn("deep_reasoning", "hi") is True

        # Never enable thinking on constrained JSON or native tool-calling prompts
        json_prompt = ChatPrompt(
            "hi", [{"role": "user", "content": "hi"}], json_output=True
        )
        tool_prompt = ChatPrompt(
            "hi",
            [{"role": "user", "content": "hi"}],
            tools=[{"type": "function", "function": {"name": "weather"}}],
        )
        assert _should_enable_thinking_for_turn("reasoning", json_prompt) is False
        assert _should_enable_thinking_for_turn("deep_reasoning", tool_prompt) is False

    def test_budget_logits_processor_forces_close_token_once(self):
        from llm.manager import _make_thinking_budget_processor

        close_id = 7
        proc = _make_thinking_budget_processor(close_id, budget_tokens=3)
        assert proc is not None

        # Prompt has 4 tokens; generated_len = 0, 1, 2 -> untouched
        for step in range(3):
            ids = np.array([1, 2, 3, 4] + [10] * step, dtype=np.int32)
            scores = np.array([1.0] * 10, dtype=np.float32)
            out = proc(ids, scores)
            assert float(out[0]) == pytest.approx(1.0)
            assert float(out[close_id]) == pytest.approx(1.0)

        # At generated_len == 3 -> forces close_id
        ids = np.array([1, 2, 3, 4, 10, 11, 12], dtype=np.int32)
        scores = np.array([1.0] * 10, dtype=np.float32)
        out = proc(ids, scores)
        assert int(np.argmax(out)) == close_id
        assert float(out[0]) < -1e8

        # Subsequent steps after closing -> untouched
        ids2 = np.array([1, 2, 3, 4, 10, 11, 12, close_id, 5], dtype=np.int32)
        scores2 = np.array([2.0] * 10, dtype=np.float32)
        out2 = proc(ids2, scores2)
        assert float(out2[0]) == pytest.approx(2.0)

    def test_budget_processor_respects_natural_close(self):
        from llm.manager import _make_thinking_budget_processor

        close_id = 7
        proc = _make_thinking_budget_processor(close_id, budget_tokens=2)
        # Prompt len 2 -> step 0
        proc(np.array([1, 2]), np.ones(10, dtype=np.float32))
        # Model naturally emits close_id at step 1
        proc(np.array([1, 2, close_id]), np.ones(10, dtype=np.float32))
        # Step 2 (at budget) must NOT force close_id again
        scores = np.full(10, 3.0, dtype=np.float32)
        out = proc(np.array([1, 2, close_id, 5]), scores)
        assert float(out[0]) == pytest.approx(3.0)

    def test_preopened_think_stripping_in_stream_and_cleanup(self):
        from llm.manager import clean_assistant_reply
        from llm.streaming import ThinkTagStripper

        # Pre-opened stream (no opening <think>, closing </think> split across chunks)
        stripper = ThinkTagStripper(start_inside_think=True)
        emitted = []
        for chunk in ["hidden step 1 ", "step 2 </th", "ink>\n\nVisible ", "answer!"]:
            vis = stripper.feed(chunk)
            if vis:
                emitted.append(vis)
        tail = stripper.flush()
        if tail:
            emitted.append(tail)
        assert "".join(emitted).strip() == "Visible answer!"

        # Non-streaming cleanup strips pre-opened and unclosed thinking cleanly
        assert (
            clean_assistant_reply("let me reason first\n</think>\n\nFinal answer: 42.")
            == "Final answer: 42."
        )
        assert clean_assistant_reply("<think>truncated mid-thought") == ""
        assert (
            clean_assistant_reply("Normal answer with no tags.")
            == "Normal answer with no tags."
        )

    def test_ask_llm_swaps_chat_handler_per_turn_and_restores(self, monkeypatch):
        import llm.manager as mgr

        calls: list[dict] = []
        nothink_sentinel = object()
        think_sentinel = object()

        class FakeLlama:
            def __init__(self):
                self.chat_handler = nothink_sentinel
                self._curie_chat_handler_nothink = nothink_sentinel
                self._curie_chat_handler_think = think_sentinel
                self._curie_think_close_token_id = 248069

            def tokenize(self, data):
                return [1, 2, 3, 4]

            def create_chat_completion(self, **kwargs):
                calls.append(
                    {
                        "handler": self.chat_handler,
                        "has_lp": "logits_processor" in kwargs,
                        "max_tokens": kwargs.get("max_tokens"),
                    }
                )
                return {
                    "choices": [
                        {
                            "message": {
                                "content": (
                                    "reason</think>\n\nClear final answer for testing."
                                    if self.chat_handler is think_sentinel
                                    else "Fast direct answer for testing."
                                )
                            }
                        }
                    ]
                }

        fake = FakeLlama()
        monkeypatch.delenv("CURIE_INFERENCE_SOCKET", raising=False)
        monkeypatch.setenv("LLM_THINKING_MODE", "selective")
        monkeypatch.setenv("LLM_THINKING_BUDGET_TOKENS", "256")
        monkeypatch.setattr(mgr, "Llama", FakeLlama)
        monkeypatch.setattr(
            mgr, "llama_models_cache", OrderedDict([("fake.gguf", fake)])
        )
        monkeypatch.setattr(mgr, "_background_preload_started", False)

        out_general = mgr.ask_llm(
            "Hello there", model_name="fake.gguf", role="general", max_tokens=200
        )
        out_reason = mgr.ask_llm(
            "Analyze trade-offs carefully",
            model_name="fake.gguf",
            role="reasoning",
            max_tokens=200,
        )

        assert out_general == "Fast direct answer for testing."
        assert out_reason == "Clear final answer for testing."
        assert calls[0]["handler"] is nothink_sentinel
        assert calls[0]["has_lp"] is False
        assert calls[0]["max_tokens"] == 200
        assert calls[1]["handler"] is think_sentinel
        assert calls[1]["has_lp"] is True
        assert calls[1]["max_tokens"] == 456  # 200 + 256 thinking budget
        assert fake.chat_handler is nothink_sentinel  # cleanly restored


# ── #3: Native Bridge Thread-Safety & Static SQL Verification ──────────────


class TestSecurityAndConcurrencyFixes:
    def test_task_engine_native_import_is_thread_safe(self, monkeypatch):
        from agent import task_engine

        monkeypatch.setattr(task_engine, "_NATIVE_MODULE", None)
        monkeypatch.setattr(task_engine, "_NATIVE_IMPORT_ATTEMPTED", False)
        monkeypatch.setattr(task_engine, "_NATIVE_IMPORT_ERROR", None)

        barrier = threading.Barrier(6)
        results: list[object] = []
        lock = threading.Lock()

        def worker():
            barrier.wait()
            mod = task_engine._native_module()
            with lock:
                results.append(mod)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(results) == 6
        # Every thread sees the exact same result (never a None race while another imports)
        assert len({id(r) for r in results}) == 1

    def test_knowledge_library_rejects_xxe_with_defusedxml(self):
        from services.knowledge_library import parse_feed

        xxe = (
            b'<?xml version="1.0"?>'
            b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            b"<rss><channel><item><title>&xxe;</title></item></channel></rss>"
        )
        with pytest.raises(ValueError):
            parse_feed(xxe)


# ── #4: Voice Spoken Previews, Slack Streaming, Signal Attachments ─────────


class TestVoiceSlackSignalPolish:
    def test_voice_preview_has_no_markdown_while_telegram_keeps_markdown(self):
        from agent.intent_router import ToolRequest
        from services.action_previews import prepare_action_preview

        req = ToolRequest(
            "reminder_create",
            {"message": "Call the dentist", "due_at": "2026-12-20T09:00:00Z"},
            needs_approval=True,
            explanation="create a reminder",
        )
        _, voice_text = asyncio.run(
            prepare_action_preview(req, "owner-voice", {"_connector": "voice"})
        )
        _, tg_text = asyncio.run(
            prepare_action_preview(req, "owner-tg", {"_connector": "telegram"})
        )

        assert "**" not in voice_text
        assert "`" not in voice_text
        assert "\n1." not in voice_text
        assert "Call the dentist" in voice_text

        assert "**Preview" in tg_text
        assert "`" in tg_text

    def test_action_router_voice_approval_uses_spoken_phrasing(self):
        from agent.action_router import execute_request
        from agent.intent_router import ToolRequest

        req = ToolRequest(
            "reminder_create",
            {"message": "Call dentist", "due_at": "2026-12-20T09:00:00Z"},
            needs_approval=True,
            explanation="create a reminder",
        )
        reply = asyncio.run(
            execute_request(
                req,
                internal_id="owner-voice-2",
                profile={"_connector": "voice"},
            )
        )
        assert reply is not None
        assert "**" not in reply
        assert "`" not in reply
        assert "Say approve action" in reply

    def test_slack_stream_editor_posts_and_updates_when_enabled(self, monkeypatch):
        from connectors import slack

        monkeypatch.setenv("CURIE_SLACK_STREAMING", "true")
        posted: list[dict] = []
        updated: list[dict] = []

        class FakeClient:
            def chat_postMessage(self, **kwargs):
                posted.append(kwargs)
                return {"ts": "1700000000.000100"}

            def chat_update(self, **kwargs):
                updated.append(kwargs)
                return {"ok": True}

        editor = slack._create_slack_stream_editor(
            FakeClient(), "C123", "owner-slack-1", thread_ts="1700000000.000001"
        )
        assert editor is not None

        async def drive():
            await editor.on_token("Hello there, streaming a Slack preview response!")
            ok = await editor.finalize("Final verified Slack response.")
            return ok

        assert asyncio.run(drive()) is True
        assert len(posted) == 1
        assert posted[0]["channel"] == "C123"
        assert posted[0]["thread_ts"] == "1700000000.000001"
        assert updated[-1]["ts"] == "1700000000.000100"
        assert updated[-1]["text"] == "Final verified Slack response."

        # Disabled by default when env var unset
        monkeypatch.delenv("CURIE_SLACK_STREAMING", raising=False)
        assert (
            slack._create_slack_stream_editor(FakeClient(), "C123", "owner-slack-1")
            is None
        )

    def test_signal_attachment_validation_sanitization_and_cleanup(self, monkeypatch):
        from connectors import signal as sig

        # Reject path traversal attachment IDs
        with pytest.raises(ValueError, match="invalid attachment"):
            sig._download_signal_attachment(
                {"id": "../etc/passwd", "contentType": "text/plain"},
                "http://localhost:8080",
            )

        # Reject oversized attachments before network download
        with pytest.raises(ValueError, match="too large"):
            sig._download_signal_attachment(
                {"id": "att_1", "size": 50 * 1024 * 1024},
                "http://localhost:8080",
            )

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def raise_for_status(self):
                return None

            def iter_content(self, chunk_size):
                yield b"hello signal note"

        monkeypatch.setattr(sig.requests, "get", lambda *a, **k: FakeResp())

        # Malicious suffix gets sanitized cleanly to MIME extension (.txt)
        path, filename, ctype = sig._download_signal_attachment(
            {
                "id": "att_safe_1",
                "filename": "note.txt;rm -rf /",
                "contentType": "text/plain",
                "size": 17,
            },
            "http://localhost:8080",
        )
        try:
            assert Path(path).suffix == ".txt"
            assert Path(path).read_bytes() == b"hello signal note"
            assert ctype == "text/plain"
            assert filename == "note.txt;rm -rf /"
        finally:
            Path(path).unlink(missing_ok=True)
