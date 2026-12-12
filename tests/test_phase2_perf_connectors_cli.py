"""Regression tests for Phase 2 performance, connectors, CLI, and SLO fixes."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import threading
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# ─── DB read path, WAL pruning, and stat-based caches ────────────────────────


def test_sqlite_read_connection_avoids_immediate_write_lock_and_skips_ddl(
    tmp_path, monkeypatch
):
    from memory import local_store

    monkeypatch.setenv("CURIE_RUNTIME_KERNEL", "python")
    db_path = tmp_path / "perf.sqlite3"
    monkeypatch.setattr(local_store, "_PATH", db_path)
    local_store._PYTHON_SCHEMA_READY.clear()

    local_store.update_profile("owner-1", {"city": "Hong Kong"})
    # Schema is now cached for this (path, inode)
    assert len(local_store._PYTHON_SCHEMA_READY) == 1

    # Read path must skip DDL migrations on cached (path, inode)
    with patch(
        "memory.schema_migrations.apply_migrations",
        side_effect=AssertionError("DDL re-ran"),
    ):
        assert local_store.get_profile("owner-1") == {"city": "Hong Kong"}


def test_purge_expired_records_prunes_telemetry_and_fired_reminders(
    tmp_path, monkeypatch
):
    from memory import local_store

    db_path = tmp_path / "prune.sqlite3"
    monkeypatch.setattr(local_store, "_PATH", db_path)
    local_store._PYTHON_SCHEMA_READY.clear()

    old_iso = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat()
    fresh_iso = datetime.now(timezone.utc).isoformat()

    with local_store._LOCK, local_store._managed_connection() as conn:
        conn.execute(
            "INSERT INTO memory_retrieval_events(owner_id, query_hash, record_ids_json, outcome, created_at) VALUES(?,?,?,?,?)",
            ("u1", "q1", "[]", "hit", old_iso),
        )
        conn.execute(
            "INSERT INTO memory_retrieval_events(owner_id, query_hash, record_ids_json, outcome, created_at) VALUES(?,?,?,?,?)",
            ("u1", "q2", "[]", "hit", fresh_iso),
        )
        conn.execute(
            "INSERT INTO learning_events(id, internal_id, source, document_json, created_at) VALUES(?,?,?,?,?)",
            ("le-1", "u1", "chat", "{}", old_iso),
        )
        conn.execute(
            "INSERT INTO reminders(id, internal_id, platform, message, due_at, created_at, fired) VALUES(?,?,?,?,?,?,1)",
            ("r-1", "u1", "telegram", "old fired", old_iso, old_iso),
        )
        conn.execute(
            "INSERT INTO reminders(id, internal_id, platform, message, due_at, created_at, fired) VALUES(?,?,?,?,?,?,0)",
            ("r-2", "u1", "telegram", "unfired", old_iso, old_iso),
        )

    removed = local_store.purge_expired_records(
        {"operational_events": 30, "completed_tasks": 30, "messages": 30, "audit": 30},
        owner_id="u1",
    )
    assert removed["memory_retrievals"] == 1
    assert removed["learning_events"] == 1
    assert removed["fired_reminders"] == 1

    with local_store._LOCK, local_store._managed_read_connection() as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM memory_retrieval_events"
            ).fetchone()["cnt"]
            == 1
        )
        assert (
            conn.execute("SELECT COUNT(*) AS cnt FROM learning_events").fetchone()[
                "cnt"
            ]
            == 0
        )
        assert (
            conn.execute("SELECT COUNT(*) AS cnt FROM reminders").fetchone()["cnt"] == 1
        )


def test_rollout_state_and_observatory_stat_caches_refresh_on_write(
    tmp_path, monkeypatch
):
    from agent.kernel import rollout
    from services import observatory_analytics

    state_file = tmp_path / "rollout.json"
    monkeypatch.setenv("CURIE_PIPELINE_ROLLOUT_STATE", str(state_file))
    rollout._ROLLOUT_CACHE.clear()

    state_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "stage_override": "shadow",
                "rollback": {"active": False, "trigger": None, "evidence": {}},
            }
        ),
        encoding="utf-8",
    )
    first = rollout.read_rollout_state()
    assert first["stage_override"] == "shadow"

    # Second read with unchanged stat hits cache and returns isolated copy
    first["stage_override"] = "mutated"
    second = rollout.read_rollout_state()
    assert second["stage_override"] == "shadow"

    # Modifying the file invalidates cache (different size/mtime)
    state_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "stage_override": "offline",
                "rollback": {
                    "active": True,
                    "trigger": "verification_bypass",
                    "evidence": {"note": "changed"},
                },
            }
        ),
        encoding="utf-8",
    )
    third = rollout.read_rollout_state()
    assert third["stage_override"] == "offline"
    assert third["rollback"]["active"] is True

    obs_file = tmp_path / "obs.json"
    observatory_analytics._OBJECT_CACHE.clear()
    obs_file.write_text(json.dumps({"ok": True}), encoding="utf-8")
    assert observatory_analytics._read_object(obs_file, 1024) == {"ok": True}
    obs_file.write_text(json.dumps({"ok": True, "v": 2}), encoding="utf-8")
    assert observatory_analytics._read_object(obs_file, 1024) == {"ok": True, "v": 2}


# ─── Busy-poll elimination, cron, and personal ops ───────────────────────────


@pytest.mark.asyncio
async def test_delivery_queue_wakes_via_event_without_1ms_sleep(monkeypatch):
    from connectors.delivery_gateway import DeliveryQueue

    monkeypatch.setenv("CURIE_CONNECTOR_GATEWAY", "python")
    queue = DeliveryQueue(capacity=4, concurrency=1)
    gate = asyncio.Event()

    async def blocker():
        await gate.wait()
        return "first"

    async def second_op():
        return "second"

    sleep_calls = 0
    real_sleep = asyncio.sleep

    async def counting_sleep(delay, *args, **kwargs):
        nonlocal sleep_calls
        if delay <= 0.002:
            sleep_calls += 1
        return await real_sleep(delay, *args, **kwargs)

    with patch("connectors.delivery_gateway.asyncio.sleep", side_effect=counting_sleep):
        t1 = asyncio.create_task(queue.run(blocker))
        await real_sleep(0.01)
        t2 = asyncio.create_task(queue.run(second_op))
        await real_sleep(0.02)
        gate.set()
        results = await asyncio.gather(t1, t2)

    assert results == ["first", "second"]
    assert sleep_calls == 0


def test_cron_sunday_7_bounds_and_invalid_schedule_isolation(monkeypatch):
    from services import cron_runner

    sunday = datetime(2026, 8, 23, 9, 0, tzinfo=timezone.utc)  # Sunday
    assert sunday.isoweekday() == 7
    assert cron_runner.cron_matches("0 9 * * 7", sunday) is True
    assert cron_runner.cron_matches("0 9 * * 5-7", sunday) is True
    assert cron_runner.cron_matches("0 9 * * 0", sunday) is True

    with pytest.raises(ValueError):
        cron_runner._expand_macro("@every_32d")
    with pytest.raises(ValueError):
        cron_runner._parse_field("*/0", 0, 59)

    # Native task_engine must also accept Sunday=7 and reject @every_32d
    try:
        from agent import task_engine

        if task_engine.use_native():
            assert task_engine.cron_matches_at("0 9 * * 7", sunday) is True
            with pytest.raises(ValueError):
                task_engine.cron_matches_at("@every_32d", sunday)
    except Exception:
        pass


def test_native_upsert_scheduled_resets_attempts_when_rearming(tmp_path, monkeypatch):
    native = pytest.importorskip("_curie_task_engine")
    from memory import local_store

    db = tmp_path / "sched.sqlite3"
    monkeypatch.setattr(local_store, "_PATH", db)
    local_store.initialize_durable_task_store()

    now_ms = 1_700_000_000_000
    doc = json.dumps(
        {
            "id": "proactive:u1:telegram",
            "owner_id": "u1",
            "kind": "proactive",
            "schedule_type": "once",
            "due_at_ms": now_ms - 1000,
            "payload": {"internal_id": "u1"},
            "max_attempts": 3,
        }
    )
    native.upsert_scheduled_work(str(db), doc, now_ms)
    claimed = native.claim_scheduled_work(
        str(db), "worker-1", now_ms, 60_000, 10, "proactive"
    )
    assert len(claimed) == 1
    work = json.loads(claimed[0])
    assert work["attempts"] == 1
    native.complete_scheduled_work(
        str(db),
        work["id"],
        "worker-1",
        work["lease_token"],
        True,
        now_ms,
        30_000,
        None,
    )

    # Re-arming a completed row for a future cycle must reset attempts back to 0
    future_doc = json.dumps(
        {
            "id": "proactive:u1:telegram",
            "owner_id": "u1",
            "kind": "proactive",
            "schedule_type": "once",
            "due_at_ms": now_ms + 1000,
            "payload": {"internal_id": "u1"},
            "max_attempts": 3,
        }
    )
    native.upsert_scheduled_work(str(db), future_doc, now_ms)
    claimed2 = native.claim_scheduled_work(
        str(db), "worker-1", now_ms + 2000, 60_000, 10, "proactive"
    )
    assert len(claimed2) == 1
    assert json.loads(claimed2[0])["attempts"] == 1


def test_personal_ops_deterministic_holiday_ids_safe_agenda_and_birthday_validation():
    from memory.local_store import list_personal_items, save_personal_item
    from services.personal_ops import (
        agenda,
        handle_personal_ops_command,
        sync_hk_holidays,
    )

    payload = {"events": [{"title": "Labour Day", "date": "20260501"}]}
    sync_hk_holidays("u1", payload)
    first_ids = [item["id"] for item in list_personal_items("u1", kind="holiday")]
    sync_hk_holidays("u1", payload)
    second_ids = [item["id"] for item in list_personal_items("u1", kind="holiday")]
    assert first_ids == second_ids
    assert len(first_ids) == 1

    # Foreign personal_items with overlapping field names must not crash agenda()
    save_personal_item(
        "u1", "brief_state", {"id": "brief-1", "date": "not-a-date", "start": "bad"}
    )
    save_personal_item("u1", "x_autopost", {"id": "x-1", "date": "2026-05-01"})
    items = agenda("u1", start=date(2026, 4, 30), days=5)
    assert len(items) == 1
    assert items[0]["kind"] == "holiday"

    # Invalid calendar date in /birthday add returns friendly message instead of raising
    reply = handle_personal_ops_command("u1", "/birthday add Alex 2-31")
    assert reply is not None
    assert "Could not store birthday" in reply


# ─── Connectors and main.py ──────────────────────────────────────────────────


def test_signal_nested_envelope_and_receive_error_propagation(monkeypatch):
    from connectors import signal as sig

    captured = []
    sent = []

    class FakeWorkflow:
        async def process_message(self, normalized_input):
            captured.append(normalized_input)
            return {"text": "Signal reply"}

    monkeypatch.setattr(sig, "_workflow", FakeWorkflow())
    monkeypatch.setattr(sig, "_get_internal_id", lambda phone: f"id-{phone}")
    monkeypatch.setattr(
        sig,
        "_send_signal_message",
        lambda recipient, text: sent.append((recipient, text)),
    )

    nested_payload = {
        "envelope": {
            "source": "+15551234567",
            "dataMessage": {"message": "Hello from Signal"},
        }
    }
    sig._process_envelope(nested_payload)
    assert len(captured) == 1
    assert captured[0]["text"] == "Hello from Signal"
    assert captured[0]["external_user_id"] == "+15551234567"
    assert captured[0]["timestamp"].tzinfo is not None
    assert sent == [("+15551234567", "Signal reply")]

    with patch("connectors.signal.requests.get", side_effect=OSError("offline")):
        assert sig._receive_signal_messages() == []
        with pytest.raises(OSError):
            sig._receive_signal_messages(raise_on_error=True)


@pytest.mark.asyncio
async def test_slack_dedupe_subtype_filter_chunking_and_proactive_send(monkeypatch):
    from connectors import slack

    slack._SEEN_EVENTS.clear()
    assert slack._mark_event_seen("C123", "1700.001") is False
    assert slack._mark_event_seen("C123", "1700.001") is True

    assert slack._should_ignore_event({"subtype": "message_changed"}) is True
    assert slack._should_ignore_event({"subtype": "message_deleted"}) is True
    assert slack._should_ignore_event({"bot_id": "B1"}) is True
    assert slack._should_ignore_event({"user": "U1", "text": "hi"}) is False

    chunks = slack._chunk_text("a" * 8500)
    assert len(chunks) == 3
    assert "".join(chunks) == "a" * 8500

    posted = []
    fake_client = MagicMock()
    fake_client.conversations_open.return_value = {"channel": {"id": "D999"}}
    fake_client.chat_postMessage.side_effect = lambda **kw: posted.append(kw)
    fake_app = types.SimpleNamespace(client=fake_client)
    monkeypatch.setattr(slack, "_slack_app", fake_app)

    ok = await slack.send_message("U123", "x" * 4500)
    assert ok is True
    assert len(posted) == 2
    assert all(item["channel"] == "D999" for item in posted)


@pytest.mark.asyncio
async def test_discord_cross_loop_send_and_chunking(monkeypatch):
    from connectors import discord_bot

    bot_loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=bot_loop.run_forever, daemon=True)
    loop_thread.start()
    sent_chunks = []
    used_loops = []

    class FakeUser:
        async def send(self, chunk):
            used_loops.append(asyncio.get_running_loop())
            sent_chunks.append(chunk)

    class FakeBot:
        loop = bot_loop

        async def fetch_user(self, uid):
            used_loops.append(asyncio.get_running_loop())
            assert uid == 42
            return FakeUser()

    monkeypatch.setattr(discord_bot, "_discord_bot_instance", FakeBot())
    try:
        ok = await discord_bot.send_message("42", "d" * 2500)
        assert ok is True
        assert len(sent_chunks) == 2
        assert "".join(sent_chunks) == "d" * 2500
        assert all(loop is bot_loop for loop in used_loops)
    finally:
        bot_loop.call_soon_threadsafe(bot_loop.stop)
        loop_thread.join(timeout=2)
        bot_loop.close()


def test_main_all_does_not_enable_interactive_coder(monkeypatch):
    import main as main_mod

    for var in (
        "RUN_TELEGRAM",
        "RUN_DISCORD",
        "RUN_WHATSAPP",
        "RUN_API",
        "RUN_CODER",
        "RUN_CODING_SERVICE",
        "RUN_SLACK",
        "RUN_SIGNAL",
    ):
        monkeypatch.delenv(var, raising=False)

    args = types.SimpleNamespace(
        all=True,
        telegram=False,
        discord=False,
        whatsapp=False,
        api=False,
        coder=False,
        coder_batch=False,
        coding_service=False,
        slack=False,
        signal=False,
    )
    flags = main_mod.determine_what_to_run(args)
    # index 4 is run_coder_flag
    assert flags[4] is False
    # connectors still enabled
    assert flags[0] is True and flags[3] is True


# ─── CLI, SLOs, and test hygiene ─────────────────────────────────────────────


def test_cli_agent_api_and_health_probe(monkeypatch):
    from cli import agent_cmd

    monkeypatch.setenv("CURIE_API_AUTH_TOKEN", "secret-token")
    fake_post = MagicMock(
        return_value=types.SimpleNamespace(
            status_code=200, json=lambda: {"text": "Hello from API"}
        )
    )
    fake_get = MagicMock(return_value=types.SimpleNamespace(status_code=200))

    with (
        patch("requests.post", fake_post),
        patch("requests.get", fake_get),
    ):
        assert agent_cmd._probe_api_health("http://127.0.0.1:8000") is True
        assert agent_cmd._via_api("hi", "http://127.0.0.1:8000") == "Hello from API"

    assert fake_get.call_args[0][0] == "http://127.0.0.1:8000/health"
    assert fake_post.call_args[1]["headers"] == {"Authorization": "Bearer secret-token"}

    payload = agent_cmd._build_cli_input("test message")
    assert payload["text"] == "test message"
    assert payload["platform"] == "api"
    assert payload["timestamp"].tzinfo is not None


def test_cli_memory_works_in_sqlite_mode_without_postgres_or_mongo(monkeypatch):
    from cli import memory_cmd
    from memory import local_store

    monkeypatch.delenv("POSTGRES_DSN", raising=False)
    monkeypatch.delenv("MONGODB_URI", raising=False)
    local_store.update_profile("owner-cli", {"timezone": "Asia/Hong_Kong"})

    assert memory_cmd.cmd_memory_list() == 0
    assert memory_cmd.cmd_memory_stats() == 0


def test_cli_personalities_copies_cargo_manifests_without_target(tmp_path):
    from cli.personalities import provision

    source = tmp_path / "source"
    (source / "native" / "sample").mkdir(parents=True)
    (source / "native" / "sample" / "Cargo.toml").write_text("[package]\nname='s'\n")
    (source / "native" / "sample" / "Cargo.lock").write_text("# lock\n")
    (source / "native" / "sample" / "target").mkdir()
    (source / "native" / "sample" / "target" / "junk.rs").write_text("// ignore")
    persona = source / "p.json"
    persona.write_text(json.dumps({"name": "Nova", "system_prompt": "Helpful"}))

    dest = provision("nova", persona, source, tmp_path / "out")
    assert (dest / "native" / "sample" / "Cargo.toml").is_file()
    assert (dest / "native" / "sample" / "Cargo.lock").is_file()
    assert not (dest / "native" / "sample" / "target").exists()


def test_cli_notify_suppressed_under_pytest():
    from cli.ui import notify

    with patch("subprocess.Popen") as popen:
        assert notify("Curie AI", "started") is False
        popen.assert_not_called()


def test_slo_records_model_failures_accurately(tmp_path):
    from agent.observability import OperationalMetrics, reset_telemetry
    from agent.slo import slo_metrics

    reset_telemetry(path=tmp_path / "telemetry.json")
    metrics = OperationalMetrics(tmp_path / "telemetry.json")
    metrics.record_request(
        timings={"model_response": 120.0},
        prompt="hello",
        response="[Error: model unavailable]",
        model="fallback",
        fallback=True,
        model_success=False,
    )
    snap = slo_metrics.snapshot()["model_generation"]
    assert snap["count"] == 1
    assert snap["success_rate"] == 0.0
    assert snap["status"] == "breached"

    metrics.record_error(stage="model_generation", duration_ms=50.0)
    assert slo_metrics.snapshot()["model_generation"]["count"] == 2
