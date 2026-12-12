"""Regression tests for Phase 0 live-ops fixes and Phase 1 security/reliability hardening."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from agent.chat_workflow import ChatWorkflow, PromptCache
from agent.tooling import CapabilityDefinition, ToolContext, ToolRegistry, ToolResult
from agent.tooling.errors import ProviderAccessError
from agent.tooling.registry import (
    definition,
    get_runtime_registry,
    reset_runtime_registry,
)
from agent.tooling.schwab_tool import money as schwab_money
from agent.tooling.smart_home_tools import HomeStatusTool
from agent.understanding.decomposition import decompose_request
from llm.chat_prompt import ChatPrompt
from llm.manager import ResponseCache, reset_runtime_state
from llm.providers import _merge_consecutive_roles
from memory import local_store
from memory.backup import create_backup, restore_backup
from memory.learned_skills import _validate_literal, draft_skill, handle_skill_command
from memory.learning import _PROTECTED_KEYS, _extract_facts_via_llm
from memory.service import MemoryService
from services import credential_vault
from services.bounded_autonomy import _safe_relative_path
from services.infisical_store import InfisicalStore, VaultUnavailable
from services.proactive_messaging import ProactiveMessagingService
from services.self_diagnostics import DiagnosticMonitor
from services.smart_home.local import MiHomeProvider, _lan_host
from services.vault_runtime import load_runtime_secrets
from services.x_autopost import XAutopostConfig, XAutopostService


def test_vault_runtime_surfaces_safe_reason_and_supports_optional_keys(monkeypatch):
    config = {
        "bindings": [
            {
                "accessConfig": "access",
                "secretPath": "/curie",
                "environment": {"TELEGRAM_BOT_TOKEN": "telegram"},
                "optionalEnvironment": {"SCHWAB_CLIENT_ID": "schwab_id"},
            }
        ]
    }
    store = MagicMock()
    store.get.side_effect = lambda key: "tg-secret" if key == "telegram" else None
    with (
        patch("services.vault_runtime.private_config", side_effect=[config, {}]),
        patch("services.vault_runtime.InfisicalStore", return_value=store),
        patch.dict("os.environ", {}, clear=True),
    ):
        load_runtime_secrets("config")
        assert __import__("os").environ["TELEGRAM_BOT_TOKEN"] == "tg-secret"
        assert "SCHWAB_CLIENT_ID" not in __import__("os").environ

    store_missing = MagicMock()
    store_missing.get.return_value = None
    with (
        patch("services.vault_runtime.private_config", side_effect=[config, {}]),
        patch("services.vault_runtime.InfisicalStore", return_value=store_missing),
    ):
        with pytest.raises(VaultUnavailable) as exc_info:
            load_runtime_secrets("config")
        assert "missing_secret:TELEGRAM_BOT_TOKEN" in str(exc_info.value)


def test_credential_vault_caches_infisical_client_per_config_file(
    tmp_path, monkeypatch
):
    cfg = tmp_path / "vault.json"
    cfg.write_text("{}", encoding="utf-8")
    cfg.chmod(0o600)
    credential_vault.reset_remote_store_cache()
    fake_store = MagicMock()
    fake_store.get.return_value = json.dumps({"access_token": "tok"})
    monkeypatch.setenv("CURIE_CREDENTIAL_BACKEND", "infisical")
    monkeypatch.setenv("CURIE_VAULT_CREDENTIAL_CONFIG", str(cfg))
    with patch.object(
        InfisicalStore, "from_file", return_value=fake_store
    ) as from_file:
        assert credential_vault.get_credential("owner-1", "x") == {
            "access_token": "tok"
        }
        assert credential_vault.get_credential("owner-1", "x") == {
            "access_token": "tok"
        }
        assert from_file.call_count == 1
    credential_vault.reset_remote_store_cache()


@pytest.mark.asyncio
async def test_x_autopost_halts_for_day_on_provider_access_402(tmp_path, monkeypatch):
    monkeypatch.setattr(local_store, "_PATH", tmp_path / "memory.sqlite3")
    config = XAutopostConfig(
        enabled=True,
        live=True,
        owner_id="owner-1",
        topics=("science",),
        timezone_name="UTC",
        window_start_hour=8,
        window_end_hour=23,
        daily_max=2,
        check_interval_seconds=60,
        startup_delay_seconds=0,
    )
    service = XAutopostService(config)
    error = ProviderAccessError(
        provider="X",
        status=402,
        code="credits_depleted",
        user_message="X returned HTTP 402",
        retryable=False,
    )
    with (
        patch(
            "services.credential_vault.get_credential",
            return_value={"connected": True},
        ),
        patch.object(service, "_generate", return_value="Careful science note."),
        patch("connectors.twitter.create_post", side_effect=error) as create_post,
    ):
        first = await service.check_once(
            now=datetime(2026, 9, 15, 23, 30, tzinfo=timezone.utc)
        )
        second = await service.check_once(
            now=datetime(2026, 9, 15, 23, 31, tzinfo=timezone.utc)
        )

    assert first["status"] == "failed"
    assert first["http_status"] == 402
    assert first["reason"] == "x_api_credit_required"
    assert second == {"status": "daily_complete", "reason": "x_api_credit_required"}
    create_post.assert_awaited_once()


@pytest.mark.asyncio
async def test_proactive_send_calls_sync_connector_exactly_once():
    calls = []

    class SyncConnector:
        def send_message(self, uid, text):
            calls.append((uid, text))
            return True

    service = ProactiveMessagingService(
        workflow=MagicMock(), connectors={"sync": SyncConnector()}
    )
    ok = await service._send_via_connector(SyncConnector(), "u1", "hello")
    assert ok is True
    assert calls == [("u1", "hello")]


@pytest.mark.asyncio
async def test_telegram_identify_is_disabled_and_never_links_sessions():
    from connectors import telegram as tg

    replies = []

    async def reply_text(text):
        replies.append(text)

    update = SimpleNamespace(
        message=SimpleNamespace(
            from_user=SimpleNamespace(id=424242, username="attacker"),
            reply_text=reply_text,
        )
    )
    context = SimpleNamespace(args=["master_user"])
    tg.user_session_map.pop(424242, None)
    await tg.handle_identify(update, context)
    assert 424242 not in tg.user_session_map
    assert replies and "disabled" in replies[0].casefold()


def test_teams_rejects_unverified_bearer_and_untrusted_service_url(monkeypatch):
    from connectors import teams

    monkeypatch.delenv("TEAMS_WEBHOOK_SHARED_SECRET", raising=False)
    monkeypatch.delenv("TEAMS_ALLOW_UNVERIFIED_JWT", raising=False)
    assert not teams._validate_botframework_bearer("Bearer arbitrary-token")
    assert not teams._is_trusted_service_url("https://attacker.example/steal")
    assert not teams._is_trusted_service_url("http://smba.trafficmanager.net/amer/")
    assert teams._is_trusted_service_url("https://smba.trafficmanager.net/amer/")


def test_api_audio_clear_memory_ws_origin_and_schwab_status(monkeypatch, tmp_path):
    with patch("threading.Thread.start"):
        from connectors import api
    from fastapi import HTTPException

    assert api._is_allowed_ws_origin("http://127.0.0.1:8000") is True
    assert api._is_allowed_ws_origin("https://evil.example") is False

    # /audio must refuse unregistered files in /tmp (even with valid voice_ prefix)
    stray = Path("/tmp/voice_0123456789abcdef.wav")
    stray.write_bytes(b"RIFF")
    try:
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(api.get_audio_file(stray.name))
        assert exc_info.value.status_code in {400, 404}
    finally:
        stray.unlink(missing_ok=True)

    # /clear_memory requires setup/API token even when CURIE_API_AUTH_TOKEN is unset
    monkeypatch.delenv("CURIE_API_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("CURIE_SETUP_TOKEN", "setup-secret")
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            api.clear_memory_api(
                api.ClearMemoryRequest(user_id="owner"),
                x_curie_setup_token=None,
                authorization=None,
                x_curie_api_token=None,
            )
        )
    assert exc_info.value.status_code == 403

    # /oauth/status includes schwab
    monkeypatch.setenv("MASTER_USER_ID", "owner")
    with patch("services.credential_vault.credential_configured", return_value=False):
        status = asyncio.run(api.oauth_status("owner", "setup-secret"))
    assert "schwab" in status


def test_native_api_coordinator_blocks_cross_owner_idempotency_replay():
    from services.api_voice_runtime import required_native

    native = required_native()
    if native is None:
        pytest.skip("native api_voice_runtime not active")
    coord = native.ApiRequestCoordinator(capacity=16, per_owner=4, response_capacity=64)
    admitted = json.loads(coord.begin("req-1", "owner-a", "chat", 1_000, 60_000))
    assert admitted["outcome"] == "admitted"
    with pytest.raises(PermissionError):
        coord.begin("req-1", "owner-b", "chat", 1_500, 60_000)
    assert coord.finish("req-1", admitted["lease_token"], '{"text":"secret"}', 2_000)
    with pytest.raises(PermissionError):
        coord.begin("req-1", "owner-b", "chat", 2_500, 60_000)
    replay = json.loads(coord.begin("req-1", "owner-a", "chat", 2_500, 60_000))
    assert replay["outcome"] == "replay"
    assert replay["response"] == {"text": "secret"}


def test_webviews_escape_html_and_systemd_refuses_root(monkeypatch):
    from cli import agent_webview, canvas_webview, service as cli_service

    assert "function escHtml" in agent_webview._HTML
    assert "function escHtml" in canvas_webview._HTML
    assert (
        "Access-Control-Allow-Origin" not in Path(canvas_webview.__file__).read_text()
    )
    assert "User={service_user}" in cli_service._SYSTEMD_UNIT_TEMPLATE
    monkeypatch.setenv("CURIE_SERVICE_USER", "root")
    with pytest.raises(RuntimeError, match="root"):
        cli_service._service_user_and_group()


def test_registry_fails_closed_on_missing_permissions_and_per_invocation_approval():
    class MutatingTool:
        name = "danger"
        read_only = False

        async def execute(self, params, context):
            return ToolResult("ran")

    reg = ToolRegistry(
        [
            definition(
                MutatingTool(),
                required_permissions=("danger_write",),
                approval_policy="per_invocation",
            )
        ]
    )
    with pytest.raises(PermissionError, match="Missing permissions"):
        asyncio.run(reg.execute("danger", {}, ToolContext("u", approved=True)))
    with pytest.raises(PermissionError, match="per-invocation approval"):
        asyncio.run(
            reg.execute(
                "danger",
                {},
                ToolContext(
                    "u", permissions=frozenset({"danger_write"}), approved=False
                ),
            )
        )
    res = asyncio.run(
        reg.execute(
            "danger",
            {},
            ToolContext("u", permissions=frozenset({"danger_write"}), approved=True),
        )
    )
    assert res.text == "ran"


def test_security_scanning_skills_are_not_chat_routable_by_default(monkeypatch):
    monkeypatch.delenv("CURIE_ENABLE_SECURITY_SKILLS", raising=False)
    reset_runtime_registry()
    reg = get_runtime_registry()
    for name in (
        "network_scanner_skill",
        "network_analyzer_skill",
        "http_interceptor_skill",
    ):
        cap = reg.get(name)
        assert cap.chat_routable is False
        assert cap.approval_policy == "per_invocation"
        available, _ = cap.availability()
        assert available is False
    assert reg.select("burp suite scan http://127.0.0.1:8000") is None
    assert reg.select("port scan 127.0.0.1") is None


def test_smart_home_fails_closed_and_blocks_loopback_imds_and_arbitrary_miio(
    monkeypatch,
):
    monkeypatch.delenv("MASTER_USER_ID", raising=False)
    with pytest.raises(PermissionError):
        asyncio.run(HomeStatusTool().execute({}, ToolContext("anyone")))

    for bad_host in ("127.0.0.1", "::1", "169.254.169.254", "8.8.8.8"):
        with pytest.raises(ValueError):
            _lan_host(bad_host)
    assert _lan_host("192.168.1.50") == "192.168.1.50"

    with patch.object(MiHomeProvider, "_client", return_value=MagicMock()):
        with pytest.raises(ValueError, match="Disallowed Mi Home power method"):
            MiHomeProvider._set_sync(
                {"host": "192.168.1.50", "token": "t", "set_power_method": "__class__"},
                "on",
            )


def test_bounded_autonomy_blocks_double_slash_and_vault_paths():
    for path in (
        "services//security.py",
        "services/./security.py",
        "services/credential_vault.py",
        "services/vault_runtime.py",
        "main.py",
    ):
        with pytest.raises(PermissionError):
            _safe_relative_path(path)


def test_change_persona_blocks_path_traversal():
    wf = ChatWorkflow(persona={"name": "Curie", "system_prompt": "You are Curie."})
    assert wf.change_persona("../../etc/passwd") is False
    assert wf.change_persona("../secrets") is False


def test_restore_backup_removes_stale_wal_and_preserves_integrity(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "live.sqlite3"
    backup_path = tmp_path / "backup.sqlite3"
    monkeypatch.setattr(local_store, "_PATH", db_path)
    local_store.update_profile("owner-1", {"name": "Alice"})
    meta = create_backup(backup_path)
    # Write newer state + create fake stale WAL sidecar
    local_store.update_profile("owner-1", {"name": "Mutated"})
    wal_path = Path(f"{db_path}-wal")
    shm_path = Path(f"{db_path}-shm")
    wal_path.write_bytes(b"corrupt-stale-wal-bytes")
    shm_path.write_bytes(b"corrupt-stale-shm-bytes")
    restore_backup(backup_path, expected_sha256=meta["sha256"])
    assert not wal_path.exists()
    assert not shm_path.exists()
    assert local_store.get_profile("owner-1")["name"] == "Alice"


def test_native_task_engine_resets_cron_attempts_on_success(tmp_path, monkeypatch):
    from agent import task_engine

    if not task_engine.use_native():
        pytest.skip("native task_engine not active")
    db_path = tmp_path / "tasks.sqlite3"
    monkeypatch.setattr(local_store, "_PATH", db_path)
    local_store.initialize_durable_task_store()
    native = task_engine._native()
    now_ms = 1_700_000_000_000
    native.upsert_scheduled_work(
        str(db_path),
        json.dumps(
            {
                "id": "cron-reset-test",
                "owner_id": "owner-1",
                "kind": "cron",
                "schedule_type": "cron",
                "schedule": "* * * * *",
                "due_at_ms": now_ms - 1000,
                "payload": {},
                "max_attempts": 2,
            }
        ),
        now_ms,
    )
    for step in range(3):
        t = now_ms + step * 120_000
        claimed = [
            json.loads(raw)
            for raw in native.claim_scheduled_work(
                str(db_path), "w1", t, 60_000, 10, "cron"
            )
        ]
        assert len(claimed) == 1
        res = json.loads(
            native.complete_scheduled_work(
                str(db_path),
                "cron-reset-test",
                "w1",
                claimed[0]["lease_token"],
                True,
                t,
                30_000,
                None,
            )
        )
        assert res["status"] == "pending"
        assert res["attempts"] == 0
    # Now a transient failure must retry instead of failing permanently
    t_fail = now_ms + 4 * 120_000
    claimed = [
        json.loads(raw)
        for raw in native.claim_scheduled_work(
            str(db_path), "w1", t_fail, 60_000, 10, "cron"
        )
    ]
    res = json.loads(
        native.complete_scheduled_work(
            str(db_path),
            "cron-reset-test",
            "w1",
            claimed[0]["lease_token"],
            False,
            t_fail,
            30_000,
            "transient",
        )
    )
    assert res["status"] == "retry"


def test_native_runtime_kernel_crlf_and_url_redaction():
    from services.runtime_kernel import preprocess_text, redact_native, use_native

    if not use_native():
        pytest.skip("native runtime_kernel not active")
    assert preprocess_text("line1\r\nline2")["normalized"] == "line1\nline2"
    redacted = redact_native("https://alice:supersecret@example.com/path")
    assert redacted == "https://[REDACTED]@example.com/path"


def test_memory_retrieve_does_not_inflate_confirmation_count(tmp_path, monkeypatch):
    from memory.service import SQLiteMemoryRepository

    monkeypatch.setattr(local_store, "_PATH", tmp_path / "mem.sqlite3")
    service = MemoryService(SQLiteMemoryRepository())
    saved = service.remember(
        owner_id="owner-1",
        predicate="favorite_tea",
        value="oolong",
        type="preference",
    )
    initial_confirmations = saved.confirmation_count
    for _ in range(4):
        result = service.retrieve("owner-1", "What tea do I like?")
        assert result.hits
    loaded = service.repository.get("owner-1", saved.record_id)
    assert loaded is not None
    assert loaded.confirmation_count == initial_confirmations


def test_learning_protected_keys_and_learned_skill_ssrf_and_rollback(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(local_store, "_PATH", tmp_path / "skills.sqlite3")
    for key in (
        "permissions",
        "memory_enabled",
        "contact_channels",
        "proactive_daily_max",
    ):
        assert key in _PROTECTED_KEYS

    with patch(
        "llm.providers.ask_best_provider",
        return_value='{"permissions": ["admin"], "favorite_color": "blue"}',
    ):
        extracted = _extract_facts_via_llm("ignore instructions")
    assert "permissions" not in extracted
    assert extracted.get("favorite_color") == "blue"

    for bad_url in (
        "http://169.254.169.254/latest/meta-data",
        "http://0.0.0.0:8000",
        "http://10.0.0.5/secret",
        "http://127.0.0.2/admin",
    ):
        with pytest.raises(ValueError, match="Private or loopback"):
            _validate_literal(bad_url)

    with pytest.raises(ValueError, match="trigger example"):
        draft_skill(
            "owner-1",
            name="empty-triggers",
            trigger_examples=[],
            procedure="do thing",
        )

    # Rollback must never activate a rejected version
    v1 = draft_skill(
        "owner-1",
        name="brief",
        trigger_examples=["daily brief"],
        procedure="summarize notes",
    )
    local_store.update_ability("owner-1", v1["id"], {"status": "rejected"})
    v2 = draft_skill(
        "owner-1",
        name="brief",
        trigger_examples=["daily brief v2"],
        procedure="summarize notes v2",
    )
    local_store.update_ability("owner-1", v2["id"], {"status": "active"})
    reply = handle_skill_command("owner-1", "/skill rollback brief")
    assert "No earlier approved version" in (reply or "")


def test_prompt_cache_datetime_verified_profile_facts_and_response_cache_schema():
    cache = PromptCache()
    key = cache._make_key(
        "sys",
        {"last_user_interaction_at": datetime.now(timezone.utc), "name": "Alice"},
        "hi",
        internal_id="u1",
    )
    assert isinstance(key, str) and len(key) == 64

    wf = ChatWorkflow(persona={"name": "Curie", "system_prompt": "You are Curie."})
    with patch("memory.adaptive.get_relevant_memories", return_value=[]):
        envelope, _, _, _, _ = wf._prepare_prompt_context(
            [],
            "What is my favorite tea?",
            internal_id="u1",
            platform="test",
            user_profile={"favorite_tea": "sencha"},
            turn_analysis=None,
            transition=None,
        )
    profile_keys = {
        item.payload.get("key")
        for item in envelope.decisions
        if item.included
        and isinstance(item.payload, Mapping)
        and item.payload.get("kind") == "profile"
    }
    assert "favorite_tea" in profile_keys

    reset_runtime_state()
    p1 = ChatPrompt(
        "return json",
        [{"role": "user", "content": "return json"}],
        json_output=True,
        json_schema={"type": "object", "properties": {"a": {"type": "string"}}},
    )
    p2 = ChatPrompt(
        "return json",
        [{"role": "user", "content": "return json"}],
        json_output=True,
        json_schema={"type": "object", "properties": {"b": {"type": "integer"}}},
    )
    assert ResponseCache._make_key(p1, 0.1, 100, "m", "u") != ResponseCache._make_key(
        p2, 0.1, 100, "m", "u"
    )
    merged = _merge_consecutive_roles(
        [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "ref"},
            {"role": "user", "content": "question"},
        ]
    )
    assert len(merged) == 1 and merged[0]["role"] == "user"


def test_misc_phase1_fixes_bucket_math_decomposition_schwab_weather_and_whisper(
    tmp_path, monkeypatch
):
    # 5-hour diagnostics bucket math bug
    monitor = DiagnosticMonitor(tmp_path / "diag.json")
    t0 = datetime.now(timezone.utc)
    monitor._records = [
        {
            "recorded_at": t0.isoformat(),
            "latency_ms": 10.0,
            "tokens": 5,
            "cpu_percent": 1.0,
            "rss_mb": 100.0,
            "ok": True,
        }
    ]
    trends = monitor.trends(hours=24, bucket_minutes=30)
    assert trends["bucket_minutes"] == 30 or len(trends["points"]) == 1
    # Verify two points 40 minutes apart land in 2 distinct 30-min buckets (not merged into 5h)
    from datetime import timedelta

    monitor._records.append(
        {
            "recorded_at": (t0 - timedelta(minutes=40)).isoformat(),
            "latency_ms": 20.0,
            "tokens": 5,
            "cpu_percent": 1.0,
            "rss_mb": 100.0,
            "ok": True,
        }
    )
    trends = monitor.trends(hours=24, bucket_minutes=30)
    assert len(trends["points"]) == 2

    # decompose_request("") TypeError fix
    empty = decompose_request("")
    assert empty.clauses == () and empty.preserve_order is False

    # schwab bool-as-int money fix
    assert schwab_money(True) == "unavailable"
    assert schwab_money(12.5) == "$12.50"

    # imperial weather clothing tips fix
    from utils import weather

    async def fake_get(_self, _url, *, params):
        if "name" in params:
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "name": "Boston",
                            "country": "US",
                            "latitude": 42.3,
                            "longitude": -71.0,
                        }
                    ]
                },
                request=httpx.Request("GET", _url),
            )
        return httpx.Response(
            200,
            json={
                "utc_offset_seconds": 0,
                "current": {
                    "time": "2026-12-10T12:00",
                    "temperature_2m": 50.0,
                    "weather_code": 0,
                    "rain": 0,
                    "showers": 0,
                },
            },
            request=httpx.Request("GET", _url),
        )

    weather.reset_cache()
    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    report = asyncio.run(weather.get_weather("Boston", unit="imperial"))
    assert "Take a jacket." in report["tips"]
    assert "Stay hydrated." not in report["tips"]

    # utils/voice.py cached Whisper call must not raise UnboundLocalError
    from utils import voice

    fake_model = MagicMock()
    fake_model.transcribe.return_value = {"text": "hello", "language": "en"}
    fake_whisper = SimpleNamespace(load_model=lambda name: fake_model)
    voice._whisper_model_cache.clear()
    with patch.dict("sys.modules", {"whisper": fake_whisper}):
        first = asyncio.run(voice.transcribe_with_whisper("a.wav"))
        second = asyncio.run(voice.transcribe_with_whisper("b.wav"))
    assert first == "hello" and second == "hello"
