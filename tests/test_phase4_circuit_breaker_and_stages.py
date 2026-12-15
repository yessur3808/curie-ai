"""Phase 4 tests: per-host circuit breakers, optional SearXNG, and decomposed workflow stages."""

from __future__ import annotations

import asyncio
import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent.workflow_controls import dispatch_deterministic_controls
from agent.workflow_react import maybe_run_semantic_react
from utils import conversions
from utils.circuit_breaker import (
    CircuitBreaker,
    get_circuit_breaker,
    list_circuit_breakers,
    reset_all_circuit_breakers,
)

find_info_mod = importlib.import_module("agent.skills.find_info")


@pytest.fixture(autouse=True)
def _clean_breakers_and_fx_cache():
    reset_all_circuit_breakers()
    conversions.reset_cache()
    yield
    reset_all_circuit_breakers()
    conversions.reset_cache()


class TestCircuitBreakerStateMachine:
    def test_closed_open_half_open_recovery(self):
        now = [100.0]

        with patch("utils.circuit_breaker.time.monotonic", side_effect=lambda: now[0]):
            cb = CircuitBreaker(
                "test-host", failure_threshold=2, recovery_timeout_seconds=30.0
            )
            assert cb.state == "closed"
            assert cb.allow_request() is True

            cb.record_failure("timeout")
            assert cb.state == "closed"
            assert cb.allow_request() is True

            cb.record_failure("http_502")
            assert cb.state == "open"
            assert cb.allow_request() is False
            assert cb.snapshot()["total_trips"] == 1

            # Still open at +15s
            now[0] = 115.0
            assert cb.allow_request() is False

            # Transitions to half_open at +31s
            now[0] = 131.0
            assert cb.state == "half_open"
            assert cb.allow_request() is True

            # Half-open failure immediately re-opens
            cb.record_failure("still_down")
            assert cb.state == "open"
            assert cb.allow_request() is False

            # Next recovery succeeds -> closed
            now[0] = 162.0
            assert cb.allow_request() is True
            cb.record_success()
            assert cb.state == "closed"
            assert cb.snapshot()["consecutive_failures"] == 0

    def test_registry_snapshot_and_reset(self):
        b = get_circuit_breaker("fx:test.example", failure_threshold=1)
        b.record_failure("boom")
        snaps = list_circuit_breakers()
        assert snaps["fx:test.example"]["state"] == "open"
        reset_all_circuit_breakers()
        assert list_circuit_breakers() == {}


class TestConversionsCircuitBreaker:
    def test_broken_primary_trips_open_and_subsequent_calls_skip_it(self):
        called_urls: list[str] = []

        class _FakeResp:
            def __init__(self, status_code: int, payload=None, json_exc=None):
                self.status_code = status_code
                self._payload = payload
                self._json_exc = json_exc

            def json(self):
                if self._json_exc:
                    raise self._json_exc
                return self._payload

        class _FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url: str):
                called_urls.append(url)
                if "exchangerate.host" in url:
                    return _FakeResp(200, json_exc=ValueError("Expecting value"))
                return _FakeResp(
                    200, payload={"result": "success", "rates": {"EUR": 0.91}}
                )

        with patch("utils.conversions.httpx.AsyncClient", return_value=_FakeClient()):
            # Call 1 (USD): primary fails (1/2), falls back to open.er-api.com
            r1 = asyncio.run(conversions.get_exchange_rates("USD"))
            assert r1 == {"EUR": 0.91}

            # Call 2 (GBP): primary fails (2/2) -> breaker trips OPEN!
            r2 = asyncio.run(conversions.get_exchange_rates("GBP"))
            assert r2 == {"EUR": 0.91}
            assert get_circuit_breaker("fx:api.exchangerate.host").state == "open"

            called_urls.clear()
            # Call 3 (JPY): exchangerate.host is OPEN -> skipped completely!
            r3 = asyncio.run(conversions.get_exchange_rates("JPY"))
            assert r3 == {"EUR": 0.91}
            assert not any("exchangerate.host" in u for u in called_urls)
            assert any("open.er-api.com" in u for u in called_urls)


class TestFindInfoCircuitBreakersAndSearxng:
    def test_ddg_breaker_skips_ddg_after_two_failures(self):
        ddg_calls = 0

        class _FailingDDGS:
            def __init__(self, timeout=12):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def text(self, query, max_results=6):
                nonlocal ddg_calls
                ddg_calls += 1
                raise RuntimeError("429 ratelimit")

        with (
            patch.dict("sys.modules", {"ddgs": SimpleNamespace(DDGS=_FailingDDGS)}),
            patch.object(
                find_info_mod,
                "_fallback_public_search_urls",
                new=AsyncMock(return_value=["https://example.org/news"]),
            ),
            patch.object(
                find_info_mod, "is_safe_url", new=AsyncMock(return_value=True)
            ),
        ):
            u1 = asyncio.run(find_info_mod.search_sources_web("latest python news"))
            u2 = asyncio.run(find_info_mod.search_sources_web("latest rust news"))
            assert u1 == ["https://example.org/news"]
            assert u2 == ["https://example.org/news"]
            assert ddg_calls == 2
            assert get_circuit_breaker("search:duckduckgo").state == "open"

            # 3rd call skips DDG completely!
            u3 = asyncio.run(find_info_mod.search_sources_web("latest go news"))
            assert u3 == ["https://example.org/news"]
            assert ddg_calls == 2

    def test_optional_searxng_provider_runs_first_and_validates_ssrf(self, monkeypatch):
        monkeypatch.setenv("CURIE_SEARXNG_URL", "http://127.0.0.1:8888")

        class _FakeResp:
            status_code = 200

            def json(self):
                return {
                    "results": [
                        {"url": "https://public.example.com/article"},
                        {"url": "http://169.254.169.254/latest/meta-data/"},
                    ]
                }

        class _FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url: str, params=None):
                assert url == "http://127.0.0.1:8888/search"
                return _FakeResp()

        async def _safe_check(u: str) -> bool:
            return u.startswith("https://public.example.com")

        with (
            patch(
                "agent.skills.find_info.httpx.AsyncClient", return_value=_FakeClient()
            ),
            patch.object(find_info_mod, "is_safe_url", side_effect=_safe_check),
        ):
            urls = asyncio.run(find_info_mod.search_sources_web("quantum computing"))
        assert urls == ["https://public.example.com/article"]
        assert get_circuit_breaker("search:searxng").state == "closed"

    def test_scrape_host_breaker_fast_fails_repeatedly_failing_domain(self):
        analyze_calls = 0

        async def _fail_analyze(_self, url: str, _query: str):
            nonlocal analyze_calls
            analyze_calls += 1
            return f"Error scraping {url}: response exceeds byte limit"

        with (
            patch.object(
                find_info_mod.DynamicScraper,
                "find_sources",
                new=AsyncMock(return_value=["https://huge.example.com/a"]),
            ),
            patch.object(
                find_info_mod.AdaptiveScraper,
                "analyze_webpage",
                new=_fail_analyze,
            ),
            patch.object(
                find_info_mod.AdaptiveScraper,
                "save_scraper_pattern",
                new=AsyncMock(),
            ),
        ):
            asyncio.run(find_info_mod.find_info("test 1"))
            asyncio.run(find_info_mod.find_info("test 2"))
            asyncio.run(find_info_mod.find_info("test 3"))
            assert analyze_calls == 3
            assert get_circuit_breaker("scrape:huge.example.com").state == "open"

            # 4th call fast-fails without calling analyze_webpage
            res4 = asyncio.run(find_info_mod.find_info("test 4"))
            assert analyze_calls == 3
            assert "couldn't find any sources" in res4.lower()


class TestDecomposedWorkflowStages:
    def test_dispatch_deterministic_controls_returns_none_for_plain_chat(self):
        user_mgr = MagicMock()
        user_mgr.get_user_profile.return_value = {}
        res = asyncio.run(
            dispatch_deterministic_controls(
                internal_id="u-ctrl",
                user_text="What is a good recipe for miso soup?",
                platform="api",
                start_time=0.0,
                user_manager=user_mgr,
            )
        )
        assert res is None

    def test_dispatch_deterministic_controls_matches_health_command(self):
        user_mgr = MagicMock()
        user_mgr.get_user_profile.return_value = {}
        res = asyncio.run(
            dispatch_deterministic_controls(
                internal_id="u-ctrl",
                user_text="/health",
                platform="api",
                start_time=0.0,
                user_manager=user_mgr,
            )
        )
        assert res is not None
        assert res["model_used"] == "runtime_health"

    def test_maybe_run_semantic_react_respects_disabled_flag(self, monkeypatch):
        monkeypatch.setenv("CURIE_REACT_READ_LOOP", "false")
        res = asyncio.run(
            maybe_run_semantic_react(
                workflow=MagicMock(),
                user_text="Should I wear a hoodie?",
                platform="telegram",
                internal_id="u-1",
                external_chat_id="c-1",
                message_id="m-1",
                dedupe_message_id="d-1",
                start_time=0.0,
                trace=MagicMock(),
                session_manager_fn=MagicMock(),
                user_manager=MagicMock(),
            )
        )
        assert res is None
