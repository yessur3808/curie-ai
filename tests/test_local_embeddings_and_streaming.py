"""Tests for built-in CPU embedding engine, LRU embedding cache, and WS/connector streaming."""

from __future__ import annotations

import datetime
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from connectors import api as api_connector
from llm import manager as llm_manager
from llm.streaming import ThrottledStreamEditor
from memory import embeddings as emb_mod


class TestLocalEmbeddingEngineAndCache:
    def test_embed_text_uses_local_engine_and_caches_vectors(self, monkeypatch):
        monkeypatch.setenv("CURIE_EMBEDDINGS_ENABLED", "true")
        monkeypatch.delenv("CURIE_EMBEDDING_URL", raising=False)
        monkeypatch.delenv("CURIE_EMBEDDING_PORT", raising=False)
        monkeypatch.delenv("CURIE_INFERENCE_SOCKET", raising=False)
        emb_mod.clear_embedding_cache()

        calls = 0

        def _fake_local(text: str):
            nonlocal calls
            calls += 1
            return [3.0, 4.0]

        with patch("llm.manager.embed_text_local", side_effect=_fake_local):
            v1 = emb_mod.embed_text("stressful meeting with Sarah")
            v2 = emb_mod.embed_text("stressful   meeting with Sarah")

        assert calls == 1
        assert v1 == v2
        assert v1 is not None
        assert abs(v1[0] - 0.6) < 1e-6 and abs(v1[1] - 0.8) < 1e-6

    def test_embed_text_local_normalizes_token_and_pooled_outputs(self, monkeypatch):
        fake_model = MagicMock()
        fake_model.create_embedding.return_value = {
            "data": [{"embedding": [0.0, 3.0, 4.0]}]
        }
        monkeypatch.setattr(llm_manager, "_embedding_model", fake_model)
        monkeypatch.setattr(
            llm_manager, "_embedding_model_name", "embeddinggemma-300M-Q8_0.gguf"
        )
        try:
            vec = llm_manager.embed_text_local("hello world")
            assert vec is not None
            assert len(vec) == 3
            assert abs(vec[1] - 0.6) < 1e-6
            assert abs(vec[2] - 0.8) < 1e-6
            assert llm_manager.memory_status()["embedding_loaded"] is True
        finally:
            monkeypatch.setattr(llm_manager, "_embedding_model", None)
            monkeypatch.setattr(llm_manager, "_embedding_model_name", "")

    def test_http_endpoint_falls_back_cleanly_to_local_engine_on_404(self, monkeypatch):
        monkeypatch.setenv("CURIE_EMBEDDINGS_ENABLED", "true")
        monkeypatch.setenv("CURIE_EMBEDDING_URL", "http://127.0.0.1:8088/v1/embeddings")
        monkeypatch.delenv("CURIE_INFERENCE_SOCKET", raising=False)
        emb_mod.clear_embedding_cache()

        fake_resp = MagicMock(ok=False, status_code=404)
        with (
            patch("requests.post", return_value=fake_resp),
            patch("llm.manager.embed_text_local", return_value=[1.0, 0.0]),
        ):
            vec = emb_mod.embed_text("fallback test query")
        assert vec == (1.0, 0.0)


class TestWebSocketStreaming:
    def test_ws_chat_streams_deltas_when_requested_and_preserves_legacy_mode(
        self, monkeypatch
    ):
        monkeypatch.delenv("CURIE_API_AUTH_TOKEN", raising=False)

        class _FakeWorkflow:
            async def process_message(self, normalized_input):
                on_token = normalized_input.get("on_token")
                if callable(on_token):
                    await on_token("Hello ")
                    await on_token("there!")
                return {
                    "text": "Hello there!",
                    "timestamp": datetime.datetime.now(datetime.timezone.utc),
                    "model_used": "best_provider:general",
                    "processing_time_ms": 42.0,
                }

        monkeypatch.setattr(api_connector, "_workflow", _FakeWorkflow())
        monkeypatch.setattr(api_connector, "get_internal_id", lambda uid: f"int-{uid}")
        monkeypatch.setattr(api_connector, "voice_session_manager", lambda: None)

        client = TestClient(api_connector.app)
        with client.websocket_connect("/ws/chat") as ws:
            # Streaming mode
            ws.send_json({"user_id": "u1", "message": "hi", "stream": True})
            f1 = ws.receive_json()
            f2 = ws.receive_json()
            f3 = ws.receive_json()
            assert f1 == {"type": "delta", "text": "Hello "}
            assert f2 == {"type": "delta", "text": "there!"}
            assert f3["type"] == "done"
            assert f3["text"] == "Hello there!"

            # Legacy single-frame mode (no stream flag)
            ws.send_json({"user_id": "u1", "message": "hi again"})
            legacy = ws.receive_json()
            assert "type" not in legacy
            assert legacy["text"] == "Hello there!"


class TestStreamEditorDefaults:
    def test_throttled_stream_editor_has_snappy_defaults(self):
        editor = ThrottledStreamEditor(
            send_initial=MagicMock(),
            edit_message=MagicMock(),
        )
        assert editor._edit_interval <= 0.6
        assert editor._min_chars <= 20
