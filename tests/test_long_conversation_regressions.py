"""Regression tests for bugs uncovered during 15+ minute continuous sessions."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock, patch

import pytest

from agent.intent_router import classify_request
from agent.react_loop import BoundedReadAgent
from agent.skills.conversions import handle_conversion, is_currency_code
from agent.skills.scheduler import is_reminder_query, parse_reminder_request
from agent.tooling.contracts import ToolContext
from agent.tooling.weather_tool import WeatherTool, _extract_bare_city_candidate
from agent.understanding.classifier import relevant_taxonomy_subset
from agent.understanding.taxonomy import IntentLeaf
from llm.manager import _sanity_filter_response
from memory.narrative_extractor import (
    extract_and_persist_narrative,
    extract_narrative_deterministic,
)
from memory.personal_graph import PersonalMemoryGraph
import utils.conversions as currency_utils


class TestDataUnitsNotCurrencies:
    def test_known_three_letter_units_are_not_currencies(self):
        for unit in ("GiB", "MiB", "KiB", "TiB", "sec", "min", "hrs", "lbs", "bit"):
            assert is_currency_code(unit) is False
        for cur in ("USD", "EUR", "GBP", "JPY", "HKD"):
            assert is_currency_code(cur) is True

    @pytest.mark.asyncio
    async def test_gib_to_mb_and_mib_conversions(self):
        res_mb = await handle_conversion("how many MB are in 4.5 GiB?")
        assert res_mb is not None
        assert "4,831" in res_mb or "4831" in res_mb

        res_mib = await handle_conversion(
            "wait is 4.5 GiB in MiB 4608? check that for me"
        )
        assert res_mib is not None
        assert "4,608" in res_mib

        res_30 = await handle_conversion("how many MiB are in 30 GiB?")
        assert res_30 is not None
        assert "30,720" in res_30

    @pytest.mark.asyncio
    async def test_currency_endpoint_falls_back_on_http_301(self):
        currency_utils.reset_cache()
        resp_301 = Mock(status_code=301)
        resp_ok = Mock(status_code=200)
        resp_ok.json = Mock(
            return_value={"result": "success", "rates": {"EUR": 0.92, "JPY": 150.0}}
        )
        with patch("utils.conversions.httpx.AsyncClient") as mock_client:
            client_inst = AsyncMock()
            client_inst.__aenter__.return_value = client_inst
            client_inst.__aexit__.return_value = AsyncMock()
            client_inst.get = AsyncMock(side_effect=[resp_301, resp_ok])
            mock_client.return_value = client_inst

            result = await currency_utils.convert_currency(100, "USD", "EUR")
            assert result is not None
            assert result["converted_amount"] == 92.0
            assert client_inst.get.call_count == 2


class TestSchedulerRecallQuestions:
    @pytest.mark.parametrize(
        "text",
        [
            "remind me again what Devon and I are doing Sunday?",
            "remind me quick who I grabbed ramen with earlier?",
            "remind me please where Clara recommended staying?",
            "remind me who I'm building the Rust telemetry daemon with?",
        ],
    )
    def test_memory_recall_questions_do_not_trigger_reminder_clarification(self, text):
        assert is_reminder_query(text) is False
        assert parse_reminder_request(text) is None

    def test_real_reminder_requests_still_match(self):
        assert is_reminder_query("remind me in 30 minutes to plug in my power bank")
        parsed = parse_reminder_request(
            "remind me in 30 minutes to plug in my power bank"
        )
        assert parsed is not None
        assert parsed["action"] == "reminder_create"


class TestWeatherToolBareCitiesAndReActCatalog:
    def test_bare_city_extraction(self):
        assert _extract_bare_city_candidate("Lisbon") == "Lisbon"
        assert _extract_bare_city_candidate("Lisbon weather") == "Lisbon"
        assert _extract_bare_city_candidate("what's the weather like?") is None
        assert _extract_bare_city_candidate("will it rain today?") is None

    @pytest.mark.asyncio
    async def test_weather_tool_accepts_bare_city_and_city_param(self):
        tool = WeatherTool()
        ctx = ToolContext(
            internal_id="owner-1",
            profile={"location": "Hong Kong"},
            platform="slack",
            permissions=frozenset(),
        )
        captured_cities: list[str] = []

        async def fake_get_weather(city: str, **_kwargs):
            captured_cities.append(city)
            return {
                "city": city,
                "description": "Clear sky",
                "temperature": 14.0,
                "source": "Open-Meteo",
            }

        with patch("utils.weather.get_weather", side_effect=fake_get_weather):
            await tool.execute({"query": "Lisbon"}, ctx)
            await tool.execute({"city": "Porto"}, ctx)
            await tool.execute({"query": "what's the weather right now?"}, ctx)

        assert captured_cities == ["Lisbon", "Porto", "Hong Kong"]

    def test_react_prioritized_catalog_filters_large_registry(self):
        class _DummyCap:
            def __init__(self, name: str):
                self.name = name
                self.description = name
                self.input_schema = {}

        catalog = {
            name: _DummyCap(name)
            for name in (
                "memory_search",
                "weather",
                "reminder_list",
                "calendar_list",
                "gmail_search",
                "bus_arrivals",
                "dashboard_snapshot",
                "hardware",
                "ram_usage",
                "network_speed",
            )
        }
        scoped = BoundedReadAgent._prioritized_catalog(
            "check the weather in Lisbon and remember what I said about Clara", catalog
        )
        assert set(scoped.keys()) == {"memory_search", "weather"}


class TestNarrativeExtractionAndEntityMerge:
    def test_ramen_with_sister_and_buddy_searchable_after_updates(
        self, tmp_path, monkeypatch
    ):
        from memory import local_store

        monkeypatch.setattr(local_store, "_PATH", tmp_path / "mem.sqlite3")
        local_store._PYTHON_SCHEMA_READY.clear()
        local_store._NATIVE_SCHEMA_READY.clear()
        owner = "owner-long-test"

        extract_and_persist_narrative(
            owner,
            "grabbed ramen with my sister Clara and my buddy Devon earlier, was such a nice reset",
            source_channel="telegram",
        )
        extract_and_persist_narrative(
            owner,
            "Clara actually recommended Alfama for staying in Lisbon",
            source_channel="telegram",
        )
        # Update Clara again; earlier ramen context must remain searchable!
        graph = PersonalMemoryGraph()
        graph.upsert_entity(
            owner, name="Clara", kind="person", summary="Recommended Alfama"
        )

        hits = graph.search_entities(owner, "who did I grab ramen with earlier?")
        names = {e.name for e in hits}
        assert "Clara" in names
        assert "Devon" in names

    def test_no_false_person_or_project_entities_from_tech_questions(self):
        det1 = extract_narrative_deterministic(
            "for a Rust PyO3 extension sharing SQLite with Python, why is panic=unwind safer?"
        )
        assert all(e["name"].lower() != "python" for e in det1["entities"])

        det2 = extract_narrative_deterministic(
            "final memory check: what project am I working on with Kenji, and what's due Monday?"
        )
        assert all(e["kind"] != "project" for e in det2["entities"])
        assert det2["threads"] == []

    def test_compound_open_loop_split_preserves_license_when_flights_booked(
        self, tmp_path, monkeypatch
    ):
        from memory import local_store

        monkeypatch.setattr(local_store, "_PATH", tmp_path / "mem2.sqlite3")
        local_store._PYTHON_SCHEMA_READY.clear()
        local_store._NATIVE_SCHEMA_READY.clear()
        owner = "owner-loop-split"

        extract_and_persist_narrative(
            owner,
            "also I still gotta renew my driver's license by Thursday and compare Lisbon flights this week",
            source_channel="telegram",
        )
        extract_and_persist_narrative(
            owner,
            "update: I finally finished comparing Lisbon flights and booked my ticket!",
            source_channel="voice",
        )
        graph = PersonalMemoryGraph()
        active_loops = [
            lp
            for thr in graph.list_threads(owner, status="active")
            for lp in thr.open_loops
        ]
        assert any("license" in lp.lower() for lp in active_loops)
        assert not any("lisbon flights" in lp.lower() for lp in active_loops)


class TestRouterDraftingAndTelemetryBoundaries:
    def test_drafting_message_about_memory_usage_does_not_call_ram_tool(self):
        from agent.skills.system_commands import detect_system_command

        draft_msg = (
            "draft a crisp 2-sentence Slack update to Kenji saying the Rust "
            "telemetry daemon passed clippy and memory usage is flat"
        )
        req = classify_request(draft_msg)
        assert req is None or req.action != "ram_usage"
        assert detect_system_command(draft_msg) is None
        assert detect_system_command("show system metrics") == "metrics"

        live_req = classify_request("check RAM usage right now")
        assert live_req is not None and live_req.action == "ram_usage"

    def test_telemetry_project_memory_question_excludes_health_dashboard(self):
        subset = relevant_taxonomy_subset(
            "remind me who I'm building the Rust telemetry daemon with?"
        )
        assert IntentLeaf.HEALTH not in subset
        assert IntentLeaf.REMINDER not in subset

        health_subset = relevant_taxonomy_subset("check Curie's telemetry dashboard")
        assert IntentLeaf.HEALTH in health_subset


class TestSanityFilterNumericFormatting:
    def test_ieee_float_and_markdown_rules_pass_sanity_filter(self):
        float_msg = "In IEEE 754 binary floating point, 0.1 + 0.2 evaluates to 0.30000000000000004."
        assert _sanity_filter_response(float_msg) == float_msg

        md_msg = "Summary:\n---------------\nAll checks passed."
        assert _sanity_filter_response(md_msg) == md_msg

    def test_gibberish_repetition_still_rejected(self):
        bad = "aaaaaaaaaaaaaaa"
        assert "invalid response" in _sanity_filter_response(bad).lower()
