"""Tests for per-personality human traits, humor/sarcasm modulation, and user adaptation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent.human_traits import (
    build_live_trait_summary,
    build_trait_directives,
    build_voice_line,
    effective_traits,
    normalize_human_traits,
)
from agent.personality_adapter import PersonalityAdapter
from agent.personality_context import PersonalityContext
from agent.presentation import voice_spec
from memory.adaptation import (
    get_preferences,
    handle_adaptation_command,
    record_explicit_feedback,
)
from utils.persona import load_persona, normalize_persona

PERSONA_FILES = (
    "curie.json",
    "andreja.json",
    "bagley.json",
    "friday.json",
    "gideon.json",
    "jarvis.json",
    "personality.json",
)


class TestPersonaTraitProfiles:
    @pytest.mark.parametrize("filename", PERSONA_FILES)
    def test_every_shipped_persona_has_valid_human_traits(self, filename):
        raw = json.loads(
            (Path("assets/personality") / filename).read_text(encoding="utf-8")
        )
        assert isinstance(raw.get("human_traits"), dict)
        persona = load_persona(filename)
        traits = persona["human_traits"]
        for key in (
            "humor_level",
            "sarcasm_level",
            "playfulness",
            "warmth",
            "candor",
            "empathy",
            "curiosity",
            "self_deprecation",
            "banter_openness",
        ):
            assert 0.0 <= traits[key] <= 1.0
        assert traits["humor_style"]
        assert traits["sarcasm_style"]
        assert len(traits["social_reflexes"]) >= 2
        assert set(traits["emotional_reflexes"]) >= {
            "distress",
            "frustration",
            "celebration",
            "banter",
        }
        assert len(traits["guardrails"]) >= 2

    def test_personas_have_distinct_humor_and_sarcasm_calibration(self):
        bagley = load_persona("bagley.json")["human_traits"]
        jarvis = load_persona("jarvis.json")["human_traits"]
        andreja = load_persona("andreja.json")["human_traits"]
        curie = load_persona("curie.json")["human_traits"]
        friday = load_persona("friday.json")["human_traits"]
        gideon = load_persona("gideon.json")["human_traits"]

        assert (
            bagley["sarcasm_level"]
            > jarvis["sarcasm_level"]
            > curie["sarcasm_level"]
            > gideon["sarcasm_level"]
        )
        assert andreja["sarcasm_level"] > curie["sarcasm_level"]
        assert (
            bagley["humor_level"]
            > friday["humor_level"]
            > curie["humor_level"]
            > gideon["humor_level"]
        )
        assert friday["warmth"] > bagley["warmth"] > gideon["warmth"]
        assert curie["warmth"] > gideon["warmth"]

    def test_minimal_custom_persona_infers_safe_clamped_defaults(self):
        custom = normalize_persona(
            {
                "name": "Nova",
                "description": "Custom bot",
                "system_prompt": "Be Nova.",
                "response_style": {"tone": "witty", "humor": "sarcastic-light"},
                "human_traits": {"sarcasm_level": 9.5, "warmth": -2.0},
            }
        )
        assert custom["human_traits"]["sarcasm_level"] == 1.0
        assert custom["human_traits"]["warmth"] == 0.0

        minimal = normalize_persona(
            {
                "name": "Echo",
                "description": "Minimal",
                "system_prompt": "Be Echo.",
                "response_style": {"tone": "analytical", "humor": "minimal"},
            }
        )
        assert minimal["human_traits"]["sarcasm_level"] <= 0.1
        assert minimal["human_traits"]["humor_level"] <= 0.2


class TestContextualTraitModulation:
    def test_playful_banter_boosts_humor_and_is_not_distress(self):
        adapter = PersonalityAdapter()
        rt = adapter.infer_context("coffee machine broke, send help lol", {}, [])
        assert rt["user_emotion"] == "banter"
        bagley = load_persona("bagley.json")
        eff = effective_traits(bagley, rt, "coffee machine broke, send help lol")
        assert not eff["restrained"]
        assert eff["banter_invited"] is True
        assert eff["effective_sarcasm"] >= bagley["human_traits"]["sarcasm_level"]
        rules = "\n".join(
            build_trait_directives(
                bagley, rt, "coffee machine broke, send help lol", compact=True
            )
        )
        assert "mood reflex (banter)" in rules
        assert "Bagley human traits:" in rules

    @pytest.mark.parametrize(
        "sensitive_text",
        [
            "I'm scared and overwhelmed right now.",
            "Help, I'm having a panic attack.",
            "The tool failed with an error.",
            "/approve action abc123",
            "No sarcasm please, just tell me straight.",
            "Give me a formal report on Q3.",
        ],
    )
    def test_sensitive_or_serious_turns_zero_sarcasm_even_for_bagley(
        self, sensitive_text
    ):
        adapter = PersonalityAdapter()
        bagley = load_persona("bagley.json")
        rt = adapter.infer_context(sensitive_text, {}, [])
        eff = effective_traits(bagley, rt, sensitive_text)
        assert eff["restrained"] is True
        assert eff["effective_sarcasm"] == 0.0
        assert eff["effective_humor"] == 0.0
        live = build_live_trait_summary(bagley, rt, sensitive_text)
        assert "Omit humor" in live

    def test_frustration_triggers_solidarity_reflex_and_dampens_teasing(self):
        adapter = PersonalityAdapter()
        text = "ugh today completely wiped me out, everything is so annoying"
        rt = adapter.infer_context(text, {}, [])
        assert rt["user_emotion"] == "frustration"
        bagley = load_persona("bagley.json")
        eff = effective_traits(bagley, rt, text)
        assert eff["effective_sarcasm"] <= 0.20
        assert eff["effective_playfulness"] <= 0.15
        rules = "\n".join(build_trait_directives(bagley, rt, text, compact=True))
        assert "mood reflex (frustration)" in rules

    def test_high_trust_warms_guarded_persona(self):
        andreja = load_persona("andreja.json")
        rt_new = {"mode": "casual", "user_emotion": "neutral", "trust_signal": "new"}
        rt_high = {"mode": "casual", "user_emotion": "neutral", "trust_signal": "high"}
        eff_new = effective_traits(andreja, rt_new, "How's your evening?")
        eff_high = effective_traits(andreja, rt_high, "How's your evening?")
        assert eff_high["effective_warmth"] > eff_new["effective_warmth"]
        assert eff_high["effective_banter"] > eff_new["effective_banter"]


class TestPromptAndAdaptationIntegration:
    def test_compact_prompt_uses_active_persona_voice_not_curie_default(self):
        jarvis = load_persona("jarvis.json")
        directives = "\n".join(
            PersonalityContext(jarvis).build_compact_prompt_directives(
                "I'm thinking of pulling an all-nighter before tomorrow's pitch."
            )
        )
        assert "- Voice (Jarvis):" in directives
        assert "Jarvis human traits:" in directives
        assert "Curie human traits:" not in directives
        assert "- Voice: warm, calm," not in directives

        bagley = load_persona("bagley.json")
        assert "- Voice (Bagley):" in build_voice_line(bagley)
        assert "deadpan" in voice_spec(bagley).casefold()

    def test_user_adaptation_overrides_humor_and_sarcasm(self):
        uid = "trait-adapt-user"
        assert get_preferences(uid)["sarcasm"] == "default"
        assert get_preferences(uid)["humor"] == "default"

        record_explicit_feedback(uid, "Please use more sarcasm with me.")
        assert get_preferences(uid)["sarcasm"] == "high"

        curie = load_persona("curie.json")
        rt = PersonalityAdapter().infer_context(
            "My printer jammed again",
            {"_adaptation": get_preferences(uid)},
            [],
        )
        eff = effective_traits(curie, rt, "My printer jammed again")
        assert eff["effective_sarcasm"] >= 0.55

        record_explicit_feedback(uid, "Actually, no sarcasm please.")
        assert get_preferences(uid)["sarcasm"] == "off"
        bagley = load_persona("bagley.json")
        rt_off = PersonalityAdapter().infer_context(
            "My printer jammed again",
            {"_adaptation": get_preferences(uid)},
            [],
        )
        eff_off = effective_traits(bagley, rt_off, "My printer jammed again")
        assert eff_off["effective_sarcasm"] == 0.0

        assert "reset" in handle_adaptation_command(uid, "/reset_preferences sarcasm")
        assert get_preferences(uid)["sarcasm"] == "default"
