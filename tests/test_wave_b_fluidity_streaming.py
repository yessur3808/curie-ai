"""Wave B tests: cross-channel continuity, warmer casual presence, SSE & voice streaming."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from agent.orchestration.model_service import ModelConversationService
from llm.chat_prompt import conversation_prompt
from llm.streaming import (
    SentenceBuffer,
    ThinkTagStripper,
    ThrottledStreamEditor,
    stream_safe_for_direct_release,
)
from memory import local_store


def test_cross_channel_history_unifies_when_per_user(tmp_path, monkeypatch):
    monkeypatch.setattr(local_store, "_PATH", tmp_path / "wave_b.sqlite3")
    monkeypatch.setenv("CURIE_RUNTIME_KERNEL", "off")
    local_store._PYTHON_SCHEMA_READY.clear()

    local_store.add_message("telegram", "owner-1", "user", "Planning my trip to Kyoto")
    local_store.add_message("telegram", "owner-1", "assistant", "Sounds great!")
    local_store.add_message("voice", "owner-1", "user", "What about train tickets?")

    # Default per_channel_user keeps platforms isolated.
    monkeypatch.setenv("SESSION_SCOPE", "per_channel_user")
    monkeypatch.delenv("CURIE_UNIFIED_HISTORY", raising=False)
    voice_only = local_store.get_history("voice", "owner-1")
    assert len(voice_only) == 1
    assert voice_only[0]["content"] == "What about train tickets?"

    # per_user unifies working history and annotates cross-channel user turns.
    monkeypatch.setenv("SESSION_SCOPE", "per_user")
    unified = local_store.get_history("voice", "owner-1")
    assert len(unified) == 3
    assert unified[0]["content"] == "[via telegram] Planning my trip to Kyoto"
    assert unified[1]["content"] == "Sounds great!"
    assert unified[2]["content"] == "What about train tickets?"


def test_warm_casual_temperature_and_evidence_cap(monkeypatch):
    monkeypatch.setenv("CURIE_CASUAL_TEMPERATURE", "0.6")
    monkeypatch.setenv("CURIE_GENERAL_MAX_TOKENS", "512")

    assert ModelConversationService.reasoning_temperature("general", 0.7) == 0.6
    # Grounded turns with evidence stay strictly capped at 0.3!
    assert (
        ModelConversationService.reasoning_temperature(
            "general", 0.7, has_evidence=True
        )
        == 0.3
    )
    assert ModelConversationService.reasoning_temperature("coding", 0.7) == 0.2
    assert ModelConversationService.token_budget("Tell me about Kyoto.") == 512


def test_think_tag_stripper_handles_chunked_hidden_reasoning():
    stripper = ThinkTagStripper()
    pieces = [
        "<thi",
        "nk>private plan ",
        "step 1</thi",
        "nk>Hello ",
        "world!",
    ]
    visible = "".join(stripper.feed(chunk) for chunk in pieces) + stripper.flush()
    assert visible == "Hello world!"


def test_sentence_buffer_respects_abbreviations_and_decimals():
    buf = SentenceBuffer(min_chars=12)
    out = []
    for chunk in [
        "Dr. Lin said ",
        "the score is 3.14 today. ",
        "How does that ",
        "sound to you? ",
        "Almost done",
    ]:
        out.extend(buf.feed(chunk))
    out.extend(buf.flush())
    assert out == [
        "Dr. Lin said the score is 3.14 today.",
        "How does that sound to you?",
        "Almost done",
    ]


@pytest.mark.asyncio
async def test_throttled_stream_editor_sends_edits_and_finalizes():
    sent = []
    edits = []

    async def send_initial(text: str):
        sent.append(text)
        return "msg-1"

    async def edit_message(handle, text: str):
        edits.append((handle, text))

    editor = ThrottledStreamEditor(
        send_initial, edit_message, edit_interval=0.2, min_chars=10
    )
    await editor.on_token("<think>hidden</think>Hello there ")
    await editor.on_token("my friend, ")
    assert len(sent) == 1
    assert "hidden" not in sent[0]
    await asyncio.sleep(0.22)
    await editor.on_token("here is a longer update for you.")
    assert len(edits) == 1
    assert await editor.finalize("Final verified answer.") is True
    assert edits[-1] == ("msg-1", "Final verified answer.")


def test_stream_safe_gate_blocks_evidence_and_drafts():
    plain = conversation_prompt("You are Curie.", [], "Hey how is your evening?")
    assert stream_safe_for_direct_release(plain, "Hey how is your evening?", "general")
    assert not stream_safe_for_direct_release(
        plain.with_evidence([{"id": "tool-1"}]), "Why?", "general"
    )
    assert not stream_safe_for_direct_release(
        plain, "Draft a short note to Maya", "general"
    )
    assert not stream_safe_for_direct_release(plain, "Debug this Python", "coding")


@pytest.mark.asyncio
async def test_model_service_streams_safe_conversation_tokens(monkeypatch):
    from llm.inference_service import close_inference_service

    def fake_ask_llm(prompt, **kwargs):
        cb = kwargs.get("on_delta")
        if cb:
            cb("<think>quiet</think>")
            cb("Good ")
            cb("evening!")
        return "Good evening!"

    monkeypatch.setenv("LLM_PROVIDER_PRIORITY", "llama.cpp")
    monkeypatch.setenv("LLM_GENERAL_PROVIDER", "local")
    local = SimpleNamespace(DEFAULT_LLAMA_MODEL="qwen3.6", ask_llm=fake_ask_llm)
    svc = ModelConversationService(local)
    received: list[str] = []
    prompt = conversation_prompt("You are Curie.", [], "How is your evening?")

    candidate = await svc.generate(
        prompt,
        "How is your evening?",
        0.5,
        owner_id="owner-stream",
        on_token=received.append,
    )
    await asyncio.sleep(0.02)
    assert candidate.text == "Good evening!"
    assert "".join(received) == "Good evening!"
    assert candidate.metadata["delivery_mode"] == "streamed_verified"
    await close_inference_service()


def test_api_chat_stream_sse_emits_deltas_and_done(monkeypatch):
    from connectors import api as api_mod

    class FakeWorkflow:
        persona = {"name": "Curie"}

        async def process_message(self, normalized_input):
            cb = normalized_input.get("on_token")
            if cb:
                await cb("Hello ")
                await cb("world!")
            return {
                "text": "Hello world!",
                "timestamp": datetime.now(timezone.utc),
                "model_used": "qwen3.6",
                "processing_time_ms": 12.5,
            }

    monkeypatch.setattr(api_mod, "_workflow", FakeWorkflow())
    monkeypatch.setattr(api_mod, "get_internal_id", lambda uid, _u=None: f"int-{uid}")
    client = TestClient(api_mod.app)
    resp = client.post(
        "/chat/stream",
        json={"user_id": "u1", "message": "Hi Curie"},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    body = resp.text
    assert "event: delta" in body
    assert '"text": "Hello "' in body
    assert "event: done" in body
    assert '"text": "Hello world!"' in body


def test_trained_voice_chat_voice_stream_pipelines_sentences(monkeypatch):
    from services.trained_voice import api as voice_api

    class FakeModel:
        async def generate(self, prompt, user, temp, **kwargs):
            cb = kwargs.get("on_token")
            if cb:
                await cb("First sentence is ready. ")
                await cb("Second sentence follows quickly.")
            return SimpleNamespace(
                text="First sentence is ready. Second sentence follows quickly.",
                model_used="qwen3.6",
                metadata={},
            )

    spoken: list[str] = []

    async def fake_make_voice(text, profile, mode):
        spoken.append(text)
        return f"/audio/chunk-{len(spoken)}.wav"

    monkeypatch.setattr(voice_api, "model", FakeModel())
    monkeypatch.setattr(voice_api, "make_voice", fake_make_voice)
    monkeypatch.setattr(voice_api, "voice_session_manager", lambda: None)

    client = TestClient(voice_api.app)
    resp = client.post(
        "/chat-voice-stream",
        json={"user_id": "u1", "message": "Tell me two sentences"},
    )
    assert resp.status_code == 200
    events = [json.loads(line) for line in resp.text.splitlines() if line.strip()]
    types = [e["type"] for e in events]
    assert "ready" in types
    assert "text_delta" in types
    audio_events = [e for e in events if e["type"] == "audio"]
    assert len(audio_events) == 2
    assert audio_events[0]["sentence"] == "First sentence is ready."
    assert audio_events[1]["sentence"] == "Second sentence follows quickly."
    done_event = next(e for e in events if e["type"] == "done")
    assert done_event["timings"]["first_audio_ms"] is not None
