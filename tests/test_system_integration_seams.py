"""End-to-end integration tests covering cross-subsystem seams across Curie AI.

Covers control-plane precedence, memory/profile isolation, Wave 1-3 hooks,
proactive/scheduler/autonomy contracts, local LLM gateway concurrency/failover,
and multi-connector formatting, streaming, dedupe, and auth boundaries.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import socketserver
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytestmark = pytest.mark.integration

# ── 1. Control-Plane Precedence, /memory, /busy & Telegram Commands ───────


class TestControlPlaneAndPrivacyIntegration:
    @pytest.mark.security
    def test_memory_commands_reach_adaptive_memory_never_system_doctor(self):
        from agent.chat_workflow import ChatWorkflow
        from memory.users import UserManager

        wf = ChatWorkflow()
        owner = UserManager.get_or_create_user_internal_id("telegram", "881001")
        for cmd in ("/memory", "/memory inspect", "/memory pause", "/memory resume"):
            res = asyncio.run(
                wf.process_message(
                    {
                        "platform": "telegram",
                        "external_user_id": "881001",
                        "external_chat_id": "881001",
                        "message_id": f"mem-{cmd}",
                        "internal_id": owner,
                        "text": cmd,
                        "timestamp": datetime.now(timezone.utc),
                    }
                )
            )
            assert res["model_used"] == "adaptive_learning", cmd
            assert "Curie Doctor" not in res["text"], cmd

    def test_nl_brief_and_schedule_controls_beat_home_observatory_and_calculator(self):
        from agent.chat_workflow import ChatWorkflow
        from memory.users import UserManager

        wf = ChatWorkflow()
        owner = UserManager.get_or_create_user_internal_id("telegram", "881002")
        UserManager.update_user_profile(
            owner,
            {
                "morning_weather_enabled": True,
                "ai_scout_enabled": True,
                "portfolio_briefs_enabled": True,
            },
        )

        # Previously hijacked by home_control
        r1 = asyncio.run(
            wf.process_message(
                {
                    "platform": "telegram",
                    "external_user_id": "881002",
                    "external_chat_id": "881002",
                    "message_id": "ctrl-1",
                    "internal_id": owner,
                    "text": "Turn off morning weather",
                    "timestamp": datetime.now(timezone.utc),
                }
            )
        )
        assert r1["model_used"] == "brief_controls"
        assert (UserManager.get_user_profile(owner) or {}).get(
            "morning_weather_enabled"
        ) is False

        # Previously hijacked by observatory_project_analytics
        r2 = asyncio.run(
            wf.process_message(
                {
                    "platform": "telegram",
                    "external_user_id": "881002",
                    "external_chat_id": "881002",
                    "message_id": "ctrl-2",
                    "internal_id": owner,
                    "text": "Stop sending me portfolio analytics briefs",
                    "timestamp": datetime.now(timezone.utc),
                }
            )
        )
        assert r2["model_used"] == "brief_controls"
        assert (UserManager.get_user_profile(owner) or {}).get(
            "portfolio_briefs_enabled"
        ) is False

        # Previously hijacked by calculator
        r3 = asyncio.run(
            wf.process_message(
                {
                    "platform": "telegram",
                    "external_user_id": "881002",
                    "external_chat_id": "881002",
                    "message_id": "ctrl-3",
                    "internal_id": owner,
                    "text": "Change my quiet hours to 11pm to 7am",
                    "timestamp": datetime.now(timezone.utc),
                }
            )
        )
        assert r3["model_used"] == "brief_controls"
        assert (UserManager.get_user_profile(owner) or {}).get(
            "proactive_quiet_hours"
        ) == {"start": 23, "end": 7}

    def test_brief_signatures_match_real_outputs_and_avoid_false_weather_optout(self):
        from memory.users import UserManager
        from services.proactive_policy import (
            _classify_stream_from_message,
            handle_targeted_brief_control,
        )

        # Real rendered outputs from analytics_brief() and autonomous_learning
        assert (
            _classify_stream_from_message(
                "A few numbers from your Observatory are worth a closer look.\n"
                "MySite: 120 active users, 450 views. These are analytics signals."
            )
            == "portfolio_briefs"
        )
        assert (
            _classify_stream_from_message(
                "A little signal from the noise, monsieur: AI chip update.\n\n"
                "Reported by 3 independent sources; not independently verified."
            )
            == "autonomous_news"
        )

        owner = "owner-no-false-weather"
        UserManager.update_user_profile(owner, {"morning_weather_enabled": True})
        assert (
            handle_targeted_brief_control(owner, "I don't need the weather today")
            is None
        )
        assert handle_targeted_brief_control(owner, "no more weather talk") is None
        # Replying to a non-bot message must NOT disable a stream
        assert (
            handle_targeted_brief_control(
                owner,
                "You can stop these",
                reply_to_text="Curie’s discoveries · 1/1 Tech espresso",
                reply_to_from_bot=False,
            )
            is None
        )
        assert (UserManager.get_user_profile(owner) or {}).get(
            "morning_weather_enabled"
        ) is True

    def test_busy_and_resume_persist_profile_snooze(self):
        from memory.users import UserManager
        from services.proactive_policy import delivery_allowed
        from utils.session import clear_user_busy, set_busy_temporarily

        owner = "owner-busy-int"
        UserManager.update_user_profile(owner, {"proactive_messaging_enabled": True})
        set_busy_temporarily(12345, min_hours=2, max_hours=3, internal_id=owner)
        prof = UserManager.get_user_profile(owner) or {}
        assert prof.get("busy") is True
        assert prof.get("proactive_snoozed_until")
        allowed, reason = delivery_allowed(prof, "general", datetime.now(timezone.utc))
        assert allowed is False and reason == "snoozed"

        clear_user_busy(12345, internal_id=owner)
        prof2 = UserManager.get_user_profile(owner) or {}
        assert prof2.get("busy") is False
        assert prof2.get("proactive_snoozed_until") is None

    def test_telegram_registers_enhancement_and_autonomy_commands_and_strips_bot_mention(
        self, monkeypatch
    ):
        from connectors import telegram

        handlers = telegram.command_handlers()
        for required in (
            "enhance",
            "aiscout",
            "autonomy",
            "autolearn",
            "opensource",
            "budgets",
            "xresearch",
            "calendar",
            "observatory",
        ):
            assert required in handlers, required

        captured = {}

        async def fake_process(norm):
            captured.update(norm)
            return {"text": "ok"}

        monkeypatch.setattr(
            telegram,
            "_runtime",
            SimpleNamespace(workflow=SimpleNamespace(process_message=fake_process)),
        )
        monkeypatch.setattr(telegram, "get_internal_id", lambda *_a: "owner-tg-cmd")
        msg = SimpleNamespace(
            chat_id=99,
            message_id=7,
            text="/enhance@CurieBot list",
            reply_to_message=None,
            reply_text=AsyncMock(),
        )
        upd = SimpleNamespace(
            message=msg, effective_user=SimpleNamespace(id=55, username="alice")
        )
        asyncio.run(telegram.handle_workflow_command(upd, SimpleNamespace()))
        assert captured["text"] == "/enhance list"

    def test_enhance_invalid_review_returns_control_error_not_llm_fallthrough(self):
        from agent.workflow_controls import dispatch_priority_controls
        from memory.users import UserManager

        res = asyncio.run(
            dispatch_priority_controls(
                internal_id="owner-enh-err",
                user_text="/enhance review nonexistent1234",
                platform="telegram",
                start_time=0.0,
                user_manager=UserManager,
            )
        )
        assert res is not None
        assert res["model_used"] == "self_enhancement_controls"


# ── 2. Memory Isolation, Reflection & Wave 1–3 Hook Seams ─────────────────


class TestMemoryAndWaveHooksIntegration:
    @pytest.mark.security
    def test_runtime_flags_blocked_from_compiler_filter_profile_records_and_prompt_facts(
        self,
    ):
        from agent.workflow_caches import select_relevant_facts
        from memory.learning import (
            _PROTECTED_KEYS,
            _filter_facts,
            is_protected_profile_key,
        )
        from memory.memory_compiler import _parse_delta_json
        from memory.service import get_memory_service

        assert is_protected_profile_key("self_enhancement_enabled")
        assert is_protected_profile_key("weather_updates_disabled")
        assert is_protected_profile_key("proactive_snoozed_until")
        assert is_protected_profile_key("busy")
        assert not is_protected_profile_key("favorite_coffee")

        delta = _parse_delta_json(
            json.dumps(
                {
                    "upsert_facts": {
                        "weather_updates_disabled": True,
                        "self_enhancement_enabled": False,
                        "busy": True,
                        "favorite_coffee": "flat white",
                    }
                }
            ),
            valid_record_ids=set(),
            valid_thread_ids=set(),
            protected_keys=_PROTECTED_KEYS,
        )
        assert dict(delta.upsert_facts) == {"favorite_coffee": "flat white"}

        # 55 runtime keys must NOT block personal facts via _MAX_FACTS (50)
        bloated_existing = {f"proactive_flag_{i}": i for i in range(55)}
        filtered = _filter_facts(
            bloated_existing,
            {"favorite_tea": "oolong", "weather_updates_disabled": True},
        )
        assert filtered == {"favorite_tea": "oolong"}

        # profile_records() & select_relevant_facts() must exclude runtime flags
        profile = {
            "favorite_coffee": "flat white",
            "self_enhancement_enabled": True,
            "morning_weather_attempt_date": "2026-12-16",
            "weather_updates_disabled": True,
            "proactive_last_bandit_context": {"hour": 8},
        }
        svc = get_memory_service()
        recs = svc.profile_records("owner-iso-prof", profile)
        assert [r.predicate for r in recs] == ["favorite_coffee"]
        selected = select_relevant_facts(
            profile, "weather self enhancement proactive coffee"
        )
        assert "favorite_coffee" in selected
        assert "self_enhancement_enabled" not in selected
        assert "weather_updates_disabled" not in selected

    def test_retrieve_does_not_persist_synthetic_profile_records_and_digest_matches_graph(
        self,
    ):
        from memory.personal_graph import embedding_body_for_record
        from memory.service import get_memory_service

        svc = get_memory_service()
        owner = "owner-no-profile-freeze"
        profile = {"favorite_city": "Kyoto"}
        sup = svc.profile_records(owner, profile)
        res = svc.retrieve(owner, "What is my favorite city?", supplemental_records=sup)
        assert any(h.record.predicate == "favorite_city" for h in res.hits)
        # Must NOT have frozen the synthetic profile-* record into memory_records
        persisted = svc.inspect(owner)
        assert not any(r.record_id.startswith("profile-") for r in persisted)
        assert (
            embedding_body_for_record("user", "city", "Kyoto", "lives in Kyoto")
            == "user city Kyoto lives in Kyoto"
        )

    def test_anaphoric_followup_uses_max_results_and_reflection_avoids_zero_source_spin(
        self, monkeypatch
    ):
        from agent.react_loop import detect_anaphoric_read_followup
        import agent.tooling.semantic_discovery as sd
        from memory import reflection

        seen_kwargs = {}

        def fake_discover(query, **kwargs):
            seen_kwargs.update(kwargs)
            return []

        monkeypatch.setattr(sd, "discover_semantic_tools", fake_discover)
        detect_anaphoric_read_followup(
            "what about there tomorrow?", [("user", "check Kyoto weather")]
        )
        assert seen_kwargs.get("max_results") == 3
        assert "max_tools" not in seen_kwargs

        # Reflection with 0 sources must enter cooldown instead of spinning every 30s
        owner = "owner-empty-reflect"
        reflection._LAST_ATTEMPT_AT.pop(owner, None)
        first = reflection.run_owner_reflection(owner)
        second = reflection.run_owner_reflection(owner)
        assert first["ran"] is True and first["source_count"] == 0
        assert second["ran"] is False and second["reason"] == "cooldown"


# ── 3. Proactive, Scheduler, Preview & Autonomy Seams ─────────────────────


class TestProactiveAutonomyAndSchedulerIntegration:
    @pytest.mark.security
    def test_opensource_publish_preview_clears_stale_parameter_hash(self, tmp_path):
        from agent.action_router import (
            _owner_scope_hash,
            _parameter_binding_hash,
            _valid_execution_authorization,
        )
        from agent.intent_router import ToolRequest
        from agent.kernel.execution import stable_idempotency_key
        from services.action_previews import ActionPreviewStore, prepare_action_preview
        import services.action_previews as ap_mod

        store = ActionPreviewStore(tmp_path / "prev")
        prev = store.create(
            "owner-os",
            action="github_contribution_publish",
            payload={"repository": "org/repo", "diff": "+x"},
            summary="Small fix",
            exact_changes="+x",
        )
        old_store = ap_mod.preview_store
        ap_mod.preview_store = store
        try:
            initial_params = {"proposal_id": prev["id"]}
            owner_hash = _owner_scope_hash("owner-os")
            idem = stable_idempotency_key(
                owner_scope_hash=owner_hash,
                plan_hash="plan-os-1",
                step_id="step-1",
                target="",
                desired_state="",
            )
            req = ToolRequest(
                "github_contribution_publish",
                initial_params,
                needs_approval=True,
                explanation="publish patch",
                idempotency_key=idem,
                authorization={
                    "owner_scope_hash": owner_hash,
                    "connector": "telegram",
                    "plan_hash": "plan-os-1",
                    "step_id": "step-1",
                    "parameter_hash": _parameter_binding_hash(initial_params),
                    "idempotency_key": idem,
                    "expires_at": (
                        datetime.now(timezone.utc) + timedelta(minutes=30)
                    ).isoformat(),
                },
            )
            updated, rendered = asyncio.run(
                prepare_action_preview(req, "owner-os", {"_connector": "telegram"})
            )
            assert "parameter_hash" not in updated.authorization
            assert rendered
            # Refresh hash over updated params (as action_router.py:398 does) and verify authorization succeeds
            updated.authorization["parameter_hash"] = _parameter_binding_hash(
                updated.params
            )
            assert _valid_execution_authorization(
                updated.authorization,
                internal_id="owner-os",
                connector="telegram",
                params=updated.params,
                idempotency_key=idem,
            )
        finally:
            ap_mod.preview_store = old_store

    @pytest.mark.security
    def test_action_router_internal_keyerror_finishes_mutation_instead_of_missing_executor(
        self, monkeypatch
    ):
        from agent import action_router
        from agent.intent_router import ToolRequest

        finished = []

        class BrokenTool:
            name = "broken_key_tool"
            version = "1"
            risk = "mutating"
            approval_policy = "never"
            audit_redactions = frozenset()
            idempotency = SimpleNamespace(mode="state_reconciled", safe_retry=True)

        class FakeRegistry:
            def get(self, name):
                if name == "broken_key_tool":
                    return BrokenTool()
                raise KeyError(name)

            async def execute(self, name, params, ctx):
                raise KeyError("internal_missing_field")

        fake_repos = SimpleNamespace(
            mutations=SimpleNamespace(
                reserve=lambda *a, **kw: None,
                finish=lambda *a, **kw: finished.append((a, kw)),
            ),
            audits=SimpleNamespace(append=lambda *a, **kw: None),
        )
        monkeypatch.setattr(
            "agent.tooling.get_runtime_registry", lambda: FakeRegistry()
        )
        monkeypatch.setattr(action_router, "_repositories", lambda: fake_repos)

        req = ToolRequest(
            "broken_key_tool",
            {},
            needs_approval=False,
            explanation="test",
            idempotency_key="idem-ke-1",
        )
        out = asyncio.run(action_router.execute_request(req, "owner-ke", {}))
        assert "do not have an executor" not in out
        assert len(finished) == 1
        assert finished[0][0][2] == "failed"

    def test_scheduler_respects_user_timezone_validates_hours_and_wakes_service(self):
        from agent.skills.scheduler import _parse_due_time, parse_reminder_request
        from services.proactive_messaging import (
            _REMINDER_WAKE_EVENTS,
            notify_reminder_scheduled,
        )
        import threading

        due = _parse_due_time("tomorrow at 9am", tz_name="Asia/Hong_Kong")
        assert due is not None
        assert due.tzinfo == timezone.utc
        # 09:00 Asia/Hong_Kong (UTC+8) == 01:00 UTC
        assert due.hour == 1 and due.minute == 0

        # Invalid hour must NOT raise ValueError
        bad = parse_reminder_request("remind me at 25:00 to sleep")
        assert bad is not None and bad["action"] == "clarify"

        ev = threading.Event()
        _REMINDER_WAKE_EVENTS.add(ev)
        try:
            notify_reminder_scheduled()
            assert ev.is_set()
        finally:
            _REMINDER_WAKE_EVENTS.discard(ev)

    def test_autonomous_news_disabled_blocks_share_and_refresh(self, monkeypatch):
        from memory.local_store import save_personal_item
        from memory.users import UserManager
        from services.autonomous_learning import (
            AutonomousLearningService,
            FINDING_KIND,
        )

        owner = "owner-news-off"
        UserManager.update_user_profile(
            owner,
            {
                "autonomous_learning_enabled": True,
                "autonomous_learning_share_enabled": True,
                "autonomous_news_enabled": False,
            },
        )
        save_personal_item(
            owner,
            FINDING_KIND,
            {
                "id": "news-f1",
                "kind": "news",
                "topic": "regional news",
                "summary": "Headline",
                "confidence": 0.9,
                "independent_source_count": 3,
                "novelty": 0.8,
                "status": "active",
                "expires_at": (
                    datetime.now(timezone.utc) + timedelta(hours=24)
                ).isoformat(),
            },
        )
        svc = AutonomousLearningService()
        assert svc.share_candidate(owner) is None
        res = asyncio.run(
            svc._refresh_finding(
                owner,
                {"id": "news-f1", "kind": "news", "topic": "news", "query": "top news"},
                datetime.now(timezone.utc),
            )
        )
        assert res is None


# ── 4. Local LLM Gateway, Failover, Thinking & NPU Seams ──────────────────


class TestLLMGatewayAndNPUIntegration:
    def test_gateway_is_threaded_and_allows_agent_role(self):
        from llm.local_gateway import Gateway, execute

        assert issubclass(Gateway, socketserver.ThreadingUnixStreamServer)
        seen = {}

        def fake_ask(prompt, **kwargs):
            seen.update(kwargs)
            return "ok"

        out = execute(
            {
                "messages": [{"role": "user", "content": "hi"}],
                "role": "agent",
                "temperature": 0.1,
                "max_tokens": 100,
            },
            fake_ask,
        )
        assert out == "ok" and seen["role"] == "agent"

    def test_gateway_failover_does_not_poison_primary_on_validation_or_prompt_too_long(
        self, monkeypatch
    ):
        from llm import gateway_failover

        gateway_failover.reset()
        monkeypatch.setattr(
            "llm.local_gateway.request",
            lambda *a, **kw: "[Error: Prompt too long for context window]",
        )
        out = gateway_failover.request_with_failover("big prompt", role="coding")
        assert "Prompt too long" in out
        assert gateway_failover._unhealthy_until == {}

    def test_npu_strips_think_tags_and_active_request_blocks_idle_unload(
        self, monkeypatch
    ):
        from llm import accelerators

        monkeypatch.setattr(accelerators, "ensure_fastflow_server", lambda: True)
        fake_resp = SimpleNamespace(
            ok=True,
            status_code=200,
            raise_for_status=lambda: None,
            json=lambda: {
                "choices": [
                    {
                        "message": {
                            "content": '<think>private reasoning</think>{"upsert_facts": {}}'
                        }
                    }
                ]
            },
        )
        monkeypatch.setattr(accelerators.requests, "post", lambda *a, **kw: fake_resp)
        out = accelerators.ask_npu("extract", 0.1, 128, json_output=True)
        assert out == '{"upsert_facts": {}}'

        # While an active request is running, unload_idle_npu must not kill _flm_process
        accelerators._flm_active_requests = 1
        try:
            assert accelerators.unload_idle_npu(1.0) is False
        finally:
            accelerators._flm_active_requests = 0


# ── 5. Connector Parity, Telegram HTML, Streaming & API Seams ─────────────


class TestConnectorParityAndDeliveryIntegration:
    def test_telegram_html_preserves_markdown_link_inside_inline_code(self):
        from utils.formatting import telegram_html

        rendered = telegram_html("Use `[Example](https://example.com)` in docs.")
        assert "\x00TG" not in rendered
        assert "<code>[Example](https://example.com)</code>" in rendered

    def test_stream_editor_never_silently_truncates_and_discards_orphan_preview(self):
        from llm.streaming import ThrottledStreamEditor

        deleted = []

        async def _send(txt):
            return "handle-1"

        async def _edit(handle, txt):
            return True

        async def _run():
            ed = ThrottledStreamEditor(
                _send, _edit, min_chars=5, max_preview_chars=220, edit_interval=0.0
            )
            await ed.on_token("Hello streaming preview")
            assert await ed.finalize("x" * 350) is False
            await ed.discard(lambda h: _async_append(deleted, h))

        async def _async_append(lst, val):
            lst.append(val)

        asyncio.run(_run())
        assert deleted == ["handle-1"]

    @pytest.mark.security
    def test_api_only_delegates_auth_to_exact_webhook_routes(self, monkeypatch):
        from fastapi.testclient import TestClient
        import connectors.api as api_mod

        monkeypatch.setenv(
            "CURIE_API_AUTH_TOKEN", "api-bearer-test-val"
        )  # pragma: allowlist secret
        import connectors.kakaotalk as kakao
        from starlette.routing import Mount

        monkeypatch.setattr(kakao, "_workflow", object())
        import secrets

        key = secrets.token_hex(16)
        monkeypatch.setenv("KAKAO_WEBHOOK_SECRET", key)
        monkeypatch.setattr(
            api_mod.app.router,
            "routes",
            [Mount("/kakao", app=kakao.kakao_app), *api_mod.app.router.routes],
        )
        client = TestClient(api_mod.app)
        # /chat still requires API bearer token
        assert (
            client.post("/chat", json={"user_id": "u1", "message": "hi"}).status_code
            == 401
        )
        assert client.post("/kakao/webhook", json={}).status_code == 401
        headers = {"X-Kakao-Webhook-Secret": key}
        assert (
            client.post("/kakao/webhook", json={}, headers=headers).status_code == 200
        )
        assert client.post("/kakao/other", json={}, headers=headers).status_code == 401

    def test_kakaotalk_generates_unique_message_ids_for_same_static_block(
        self, monkeypatch
    ):
        from fastapi.testclient import TestClient
        import connectors.kakaotalk as kakao_mod

        seen_ids = []

        async def fake_process(norm):
            seen_ids.append(norm["message_id"])
            return {"text": f"reply-{len(seen_ids)}"}

        monkeypatch.setenv(
            "KAKAO_WEBHOOK_SECRET", "kakao-test-sec"
        )  # pragma: allowlist secret
        monkeypatch.setattr(
            kakao_mod, "_workflow", SimpleNamespace(process_message=fake_process)
        )
        client = TestClient(kakao_mod.kakao_app)
        payload = {
            "userRequest": {"utterance": "hello", "user": {"id": "k-user-1"}},
            "action": {"id": "static-block-42"},
        }
        headers = {
            "X-Kakao-Webhook-Secret": "kakao-test-sec",  # pragma: allowlist secret
        }
        client.post("/webhook", json=payload, headers=headers)
        client.post("/webhook", json=payload, headers=headers)
        assert len(seen_ids) == 2
        assert seen_ids[0] != seen_ids[1]

    def test_inbound_event_accepts_unix_timestamps_and_extracted_chars_fit_inbound_cap(
        self,
    ):
        from agent.kernel.inbound import InboundEvent
        from services.media_ingestion import MAX_EXTRACTED_CHARS
        import os

        ev = InboundEvent.from_mapping(
            {
                "platform": "api",
                "external_user_id": "u-ts",
                "external_chat_id": "u-ts",
                "message_id": "m-ts",
                "text": "hello",
                "timestamp": 1765850000.5,
            }
        )
        assert ev.timestamp.tzinfo == timezone.utc
        max_msg = int(os.getenv("CURIE_MAX_MESSAGE_CHARS", "32000"))
        assert MAX_EXTRACTED_CHARS < max_msg

    def test_signal_routes_groups_deterministically_with_quote_context(
        self, monkeypatch
    ):
        import connectors.signal as sig_mod

        captured = {}
        sent = []

        async def fake_process(norm):
            captured.update(norm)
            return {"text": "group ack"}

        monkeypatch.setattr(
            sig_mod, "_workflow", SimpleNamespace(process_message=fake_process)
        )
        monkeypatch.setattr(sig_mod, "_get_internal_id", lambda src: "owner-sig-1")
        monkeypatch.setattr(
            sig_mod, "_send_signal_message", lambda tgt, txt: sent.append((tgt, txt))
        )
        sig_mod._process_envelope(
            {
                "envelope": {
                    "source": "+15550001111",
                    "timestamp": 1765850123000,
                    "dataMessage": {
                        "message": "You can stop these",
                        "timestamp": 1765850123000,
                        "groupInfo": {"groupId": "grp-abc-99"},
                        "quote": {"text": "Curie’s discoveries · 1/1 Tech espresso"},
                    },
                }
            }
        )
        assert captured["external_chat_id"] == "grp-abc-99"
        assert captured["message_id"] == "+15550001111:1765850123000"
        assert "Tech espresso" in captured["reply_to_text"]
        assert sent == [("grp-abc-99", "group ack")]


def test_gateway_status_during_generation(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Thread
    from llm import local_gateway as gateway

    started, release = Event(), Event()

    def generate(prompt, **kwargs):
        started.set()
        assert release.wait(8)
        return "complete"

    monkeypatch.setattr("llm.manager.ask_llm", generate)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CURIE_INFERENCE_SOCKET", "test.sock")
    with gateway.Gateway("test.sock", gateway.Handler) as server:
        (tmp_path / "test.sock").chmod(0o600)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                turn = pool.submit(gateway.request, "hello", role="agent")
                try:
                    assert started.wait(3)
                    assert pool.submit(gateway.status).result(timeout=3)["serialized"]
                    assert not turn.done()
                finally:
                    release.set()
                assert turn.result(timeout=3) == "complete"
        finally:
            server.shutdown()
            thread.join(timeout=3)


def test_chat_quote_and_validation_parity(monkeypatch):
    from fastapi.testclient import TestClient
    import connectors.api as api

    seen = []

    async def process(event):
        seen.append(event)
        return dict(
            text="ok",
            timestamp=datetime.now(timezone.utc),
            model_used="test",
            processing_time_ms=1,
        )

    admission = MagicMock(return_value=None)
    monkeypatch.setattr(api, "_workflow", SimpleNamespace(process_message=process))
    monkeypatch.setattr(api, "get_internal_id", lambda *_: "owner")
    monkeypatch.setattr(api, "begin_request", admission)
    monkeypatch.setattr(api, "validate_message", lambda *_: None)
    monkeypatch.setattr(api, "_api_auth_token", lambda: "")
    client = TestClient(api.app)
    for path, stream in (("/chat", False), ("/chat", True), ("/chat/stream", False)):
        payload = dict(
            user_id="user1",
            message="stop these",
            stream=stream,
            reply_to_text="  Curie's discoveries  ",
            reply_to_from_bot=False,
        )
        assert (
            client.post(
                path, json={**payload, "idempotency_key": "invalid"}
            ).status_code
            == 400
        )
        response = client.post(path, json=payload)
        assert response.status_code == 200
        if stream or path.endswith("/stream"):
            assert "event: done" in response.text
    assert len(seen) == 3
    assert all(
        e["reply_to_text"] == "Curie's discoveries" and e["reply_to_from_bot"] is False
        for e in seen
    )
    admission.assert_called_once()


def test_project_edits_reject_ambiguous_or_incomplete_changes(tmp_path, monkeypatch):
    from agent.tooling.project_tools import _propose_project_change

    path = tmp_path / "sample.py"
    path.write_text("x = 1\nx = 1\n")
    edit = {"path": path.name, "target": "x = 1", "replacement": "x = 2"}
    monkeypatch.setattr(
        "llm.manager.ask_llm", lambda *a, **kw: json.dumps({"edits": [edit]})
    )
    with pytest.raises(ValueError, match="exactly once"):
        _propose_project_change("change x", tmp_path)
    del edit["replacement"]
    with pytest.raises(ValueError, match="Invalid surgical edit"):
        _propose_project_change("change x", tmp_path)
    assert path.read_text() == "x = 1\nx = 1\n"
