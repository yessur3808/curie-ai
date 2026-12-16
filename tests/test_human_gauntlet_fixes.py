"""Regression tests for real-world bugs surfaced by the human-realism gauntlet."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from agent.orchestration.model_service import ModelConversationService
from agent.tooling.contracts import ToolContext
from agent.tooling.weather_tool import WeatherTool, _extract_bare_city_candidate
from agent.understanding.classifier import (
    classify_schema_constrained,
    relevant_taxonomy_subset,
)
from agent.understanding.taxonomy import IntentLeaf
from llm.chat_prompt import as_chat_prompt
from llm.coordination import _compact_verifier_prompt
from memory import local_store
from memory.personal_graph import PersonalMemoryGraph
from memory.users import UserManager, _validate_channel
from services.proactive_loops import (
    _humanize_loop_phrase,
    build_open_loop_candidates,
)
from utils.datetime_info import extract_city_from_message


class TestMultiChannelAndVoiceIdentity:
    def test_sqlite_accepts_voice_and_all_registered_connectors(self, monkeypatch):
        monkeypatch.delenv("POSTGRES_HOST", raising=False)
        for channel in ("voice", "trained_voice", "line", "kakaotalk", "teams", "api"):
            uid = UserManager.get_or_create_user_internal_id(
                channel=channel,
                external_id=f"user-{channel}",
                secret_username=f"{channel}_user",
                updated_by="test",
            )
            assert uid
            assert UserManager.get_external_id(uid, channel) == f"user-{channel}"

    def test_postgres_channel_allowlist_still_blocks_non_column_channels(self):
        with pytest.raises(ValueError, match="Unknown channel"):
            _validate_channel("voice", postgres=True)
        with pytest.raises(ValueError, match="Unknown channel"):
            _validate_channel("telegram; DROP TABLE users;--", postgres=False)

    def test_sqlite_add_platform_id_links_cross_channel_identity(self, monkeypatch):
        monkeypatch.delenv("POSTGRES_HOST", raising=False)
        uid = UserManager.get_or_create_user_internal_id(
            channel="telegram",
            external_id="tg-alex",
            secret_username="tg_alex",  # pragma: allowlist secret
            updated_by="test",
        )
        UserManager.add_platform_id(uid, "whatsapp", "wa-alex")
        UserManager.add_platform_id(uid, "slack", "sl-alex")
        UserManager.add_platform_id(uid, "voice", "vc-alex")

        assert UserManager.get_or_create_user_internal_id("whatsapp", "wa-alex") == uid
        assert UserManager.get_or_create_user_internal_id("slack", "sl-alex") == uid
        assert UserManager.get_or_create_user_internal_id("voice", "vc-alex") == uid

    def test_sqlite_set_contact_channels_persists_without_mongo(self, monkeypatch):
        monkeypatch.delenv("POSTGRES_HOST", raising=False)
        monkeypatch.delenv("MONGODB_URI", raising=False)
        uid = UserManager.get_or_create_user_internal_id("telegram", "tg-cc")
        UserManager.set_contact_channels(
            uid,
            platform_priority=["whatsapp", "telegram"],
            blocked_platforms=["api"],
        )
        prefs = UserManager.get_contact_channels(uid)
        assert prefs["platform_priority"] == ["whatsapp", "telegram"]
        assert prefs["blocked_platforms"] == ["api"]


class TestCodingRequestsSkipProseDraftCritic:
    @pytest.mark.parametrize(
        "prompt_text",
        [
            "Write a short Python LRU cache class that deleted expired keys and switched locks cleanly, and explain why 0.1 + 0.2 == 0.30000000000000004.",
            "Write a SQL query to find duplicate user emails.",
            "Please write unit tests for the rate limiter function.",
            "Rewrite this TypeScript function to be async.",
        ],
    )
    def test_coding_generation_is_not_flagged_as_prose_draft(self, prompt_text):
        prompt = as_chat_prompt(prompt_text)
        assert not ModelConversationService.needs_draft_review(prompt_text, prompt)
        verifier = _compact_verifier_prompt(prompt, "```python\npass\n```", prompt_text)
        assert '"drafting_or_editing":true' not in verifier.messages[1]["content"]

    def test_human_message_drafts_still_use_draft_review(self):
        text = "Draft a 2-sentence text to Clara canceling coffee Thursday because I'm sick, don't send it."
        prompt = as_chat_prompt(text)
        assert ModelConversationService.needs_draft_review(text, prompt)
        verifier = _compact_verifier_prompt(prompt, "Hey Clara...", text)
        assert '"drafting_or_editing":true' in verifier.messages[1]["content"]


class TestPersonalMemoryRecallDoesNotHijackGmail:
    def test_memory_recall_who_to_email_excludes_account_read_leaves(self):
        subset = relevant_taxonomy_subset(
            "still feeling drained from that stressful conversation earlier... "
            "who was I supposed to email before Friday again?"
        )
        assert IntentLeaf.EXTERNAL_ACCOUNT_READ not in subset
        assert IntentLeaf.EXTERNAL_MESSAGING not in subset

    def test_explicit_gmail_search_still_includes_account_read(self):
        subset = relevant_taxonomy_subset(
            "Search my Gmail for invoices from Nordic Cloud"
        )
        assert IntentLeaf.EXTERNAL_ACCOUNT_READ in subset

    def test_infinitive_to_email_regex_does_not_force_gmail_search_subset(self):
        seen_prompts: list[str] = []

        def fake_call(prompt):
            seen_prompts.append(str(prompt))
            return (
                '{"intent": null, "confidence": 0.2, "entities": {}, '
                '"candidate_capability": null, "clarification": null}'
            )

        res = asyncio.run(
            classify_schema_constrained(
                "who was I supposed to email before Friday again?",
                model_call=fake_call,
                model_name="test",
                available_capabilities={
                    "gmail_search": "Search Gmail",
                    "weather": "Check weather",
                },
            )
        )
        assert res.abstained
        assert seen_prompts
        # Infinitive "to email" in a personal recall question must NEVER expose gmail_search
        assert '"gmail_search"' not in seen_prompts[0]


class TestWeatherCityTrailingAdverbsAndGeocodeGuard:
    def test_extract_city_strips_trailing_conversational_adverbs(self):
        assert extract_city_from_message("weather in Reykjavik instead") == "Reykjavik"
        assert extract_city_from_message("weather in Lisbon though?") == "Lisbon"
        assert extract_city_from_message("weather for Porto too please") == "Porto"

    def test_bare_city_candidate_handles_how_about_city_instead(self):
        assert (
            _extract_bare_city_candidate("how about Reykjavik instead?") == "Reykjavik"
        )
        assert _extract_bare_city_candidate("what about Seville actually?") == "Seville"

    def test_weather_tool_handles_geocode_value_error_gracefully(self):
        tool = WeatherTool()
        ctx = ToolContext(internal_id="u1", platform="telegram", profile={})
        with patch(
            "utils.weather.get_weather",
            new=AsyncMock(
                side_effect=ValueError("Could not find a location named 'Atlantis'")
            ),
        ):
            res = asyncio.run(tool.execute({"query": "weather in Atlantis"}, ctx))
        assert "couldn't find a weather location" in res.text.lower()
        assert "atlantis" in res.text.lower()


class TestProactiveLoopPhraseHumanization:
    def test_humanize_loop_phrase_strips_slang_and_flips_possessive(self):
        assert (
            _humanize_loop_phrase("gotta book my flight to Kyoto")
            == "book your flight to Kyoto"
        )
        assert (
            _humanize_loop_phrase("I still need to renew my passport")
            == "renew your passport"
        )

    def test_open_loop_candidate_uses_natural_question_for_verb_loops(self):
        uid = local_store.get_or_create_user("telegram", "pro-loop-human")
        graph = PersonalMemoryGraph()
        graph.upsert_thread(
            uid,
            title="gotta book my flight to Kyoto",
            summary="Kyoto trip prep",
            open_loops=("gotta book my flight to Kyoto",),
            status="active",
        )
        past = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        with local_store._LOCK, local_store._managed_connection() as conn:
            conn.execute(
                "UPDATE memory_threads SET last_active_at=? WHERE owner_id=?",
                (past, uid),
            )
        cands = build_open_loop_candidates(uid, {"proactive_messaging_enabled": True})
        assert len(cands) == 1
        assert (
            cands[0]["message"] == "Did you get a chance to book your flight to Kyoto?"
        )
        assert "gotta" not in cands[0]["message"].casefold()


class TestConnectorSuffixSanitization:
    def test_discord_and_slack_sanitize_temp_suffix(self):
        from pathlib import Path

        discord_src = Path("connectors/discord_bot.py").read_text(encoding="utf-8")
        slack_src = Path("connectors/slack.py").read_text(encoding="utf-8")
        assert r're.fullmatch(r"\.[a-z0-9]{1,12}", raw_suffix)' in discord_src
        assert r're.fullmatch(r"\.[a-z0-9]{1,12}", raw_suffix)' in slack_src
        # Confirm regex rejects traversal & oversized extensions
        for bad in (".pdf/../../evil", ".tar.gz", ".toolongextensionname", ""):
            assert not re.fullmatch(r"\.[a-z0-9]{1,12}", bad)


class TestInternalToolIdentifierSanitization:
    def test_capability_unavailable_error_uses_plain_english(self):
        from agent.tooling.errors import CapabilityUnavailableError

        err = CapabilityUnavailableError("gmail_send")
        assert "gmail_send" not in err.user_message
        assert err.user_message.startswith("Gmail is currently unavailable")

        home_err = CapabilityUnavailableError("home_control")
        assert "home_control" not in home_err.user_message
        assert home_err.user_message.startswith(
            "The smart-home control is currently unavailable"
        )

        rem_err = CapabilityUnavailableError("reminder_create")
        assert "reminder_create" not in rem_err.user_message
        assert rem_err.user_message.startswith("Reminders are currently unavailable")

    def test_user_facing_tool_error_humanizes_capability(self):
        from agent.tooling.errors import user_facing_tool_error

        msg = user_facing_tool_error(RuntimeError("boom"), "calendar_create")
        assert "calendar_create" not in msg
        assert "Google Calendar" in msg

    def test_sanitizer_rewrites_leaked_identifiers_in_prose(self):
        from agent.tooling.errors import sanitize_internal_tool_identifiers

        raw = (
            "I cannot send emails as the `gmail_send` tool is currently unavailable "
            "due to missing configuration, and the `home_control` capability isn't set up."
        )
        cleaned = sanitize_internal_tool_identifiers(
            raw, user_text="Send an email to my boss"
        )
        assert "gmail_send" not in cleaned
        assert "home_control" not in cleaned
        assert "Gmail is currently unavailable" in cleaned
        assert "the smart-home control isn't set up" in cleaned

    def test_sanitizer_preserves_fenced_code_and_explicit_developer_mentions(self):
        from agent.tooling.errors import sanitize_internal_tool_identifiers

        code_reply = "Here is an example:\n```python\ngmail_send(to='a@b.com')\n```"
        assert (
            sanitize_internal_tool_identifiers(code_reply, user_text="Show code")
            == code_reply
        )
        dev_reply = (
            "The `gmail_send` tool is registered in agent/tooling/account_tools.py."
        )
        assert (
            sanitize_internal_tool_identifiers(
                dev_reply, user_text="Where is gmail_send defined?"
            )
            == dev_reply
        )

    def test_response_policy_finalize_strips_leaked_tool_ids(self):
        from agent.orchestration.response_policy import ResponsePolicy
        from agent.personality_context import PersonalityContext

        persona = {"name": "Curie", "language_profile": {}}
        policy = ResponsePolicy(persona, PersonalityContext(persona))
        out = policy.finalize(
            "I can't check your inbox because the `gmail_search` tool isn't connected.",
            "Check my email from Sarah",
        )
        assert "gmail_search" not in out
        assert "Gmail" in out
