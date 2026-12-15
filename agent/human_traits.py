"""Per-personality human traits, humor/sarcasm modulation, and social reflexes.

Pure zero-dependency leaf module shared across persona normalization,
personality context builders, and presentation layers without crossing
tooling/connector architecture boundaries.
"""

from __future__ import annotations

import re
from typing import Any, Mapping

_SENSITIVE_OR_SERIOUS_RE = re.compile(
    r"\b(?:error|failed|failure|unavailable|approve|approval|permission|"
    r"medical|health|grief|died|death|funeral|suicide|legal|lawsuit|"
    r"financial|bankruptcy|emergency)\b|"
    r"\b(?:no jokes|no sarcasm|be serious|cut the sarcasm|drop the sarcasm|"
    r"stop joking|not funny)\b",
    re.I,
)
_EXPLICIT_SARCASM_INVITE_RE = re.compile(
    r"\b(?:be sarcastic|give me (?:some )?sarcasm|roast (?:this|that|my)|"
    r"snark(?:y)?|dry wit|tease me)\b",
    re.I,
)
_EXPLICIT_BANTER_RE = re.compile(
    r"\b(?:lol|lmao|haha+|hehe+|rofl|send help|kill me now|chaos|"
    r"terrible idea or visionary|hot take|be brutally honest|don['’]t sugarcoat)\b",
    re.I,
)

_NUMERIC_DEFAULTS: dict[str, float] = {
    "humor_level": 0.35,
    "sarcasm_level": 0.15,
    "playfulness": 0.35,
    "warmth": 0.70,
    "candor": 0.75,
    "empathy": 0.75,
    "curiosity": 0.65,
    "self_deprecation": 0.20,
    "banter_openness": 0.40,
}

_DEFAULT_GUARDRAILS: tuple[str, ...] = (
    "aim wit or sarcasm at situations, systems, or absurdities—never mock the user or their competence",
    "drop sarcasm and teasing immediately during distress, grief, emergencies, tool failures, or approval requests",
    "never force a joke, performative quirk, or closing question when a plain answer fits better",
)


def _clamp(value: Any, default: float) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return round(max(0.0, min(1.0, num)), 2)


def _infer_defaults_from_legacy(persona: Mapping[str, Any]) -> dict[str, Any]:
    """Derive sensible human_traits for minimal/custom personas lacking an explicit block."""
    style = persona.get("response_style")
    if not isinstance(style, Mapping):
        style = {}
    modulation = persona.get("style_modulation")
    casual_mod = modulation.get("casual") if isinstance(modulation, Mapping) else {}
    if not isinstance(casual_mod, Mapping):
        casual_mod = {}

    humor_text = str(style.get("humor") or "balanced").strip().casefold()
    tone_text = str(style.get("tone") or "warm").strip().casefold()
    warmth_text = str(style.get("warmth_expression") or "").strip().casefold()

    humor_level = _clamp(
        casual_mod.get("humor_level"), _NUMERIC_DEFAULTS["humor_level"]
    )
    if "humor_level" not in casual_mod:
        if any(k in humor_text for k in ("none", "minimal", "rare")):
            humor_level = 0.15
        elif any(k in humor_text for k in ("sarcastic", "sharp", "witty", "playful")):
            humor_level = 0.65
        elif "dry" in humor_text:
            humor_level = 0.45

    sarcasm_level = 0.15
    if "sarcastic" in humor_text:
        sarcasm_level = 0.60
    elif "dry" in humor_text or "sharp" in humor_text:
        sarcasm_level = 0.35
    elif any(k in humor_text for k in ("minimal", "none")):
        sarcasm_level = 0.05

    playfulness = 0.35
    if "playful" in humor_text or "witty" in tone_text:
        playfulness = 0.65
    elif any(k in tone_text for k in ("formal", "analytical")):
        playfulness = 0.20

    warmth = 0.70
    if any(k in warmth_text for k in ("high", "sincere")):
        warmth = 0.80
    elif any(
        k in warmth_text for k in ("low", "measured", "understated", "restrained")
    ):
        warmth = 0.50

    humor_style = str(style.get("humor") or "light situational wit").strip()
    sarcasm_style = (
        "light deadpan aimed at absurd situations, never the user"
        if sarcasm_level >= 0.20
        else "virtually absent; prefer plain clarity"
    )

    social_reflexes: list[str] = []
    cues = persona.get("human_cues")
    if isinstance(cues, Mapping):
        relational = str(cues.get("relational_style") or "").strip()
        if relational:
            social_reflexes.append(f"show up as a {relational}")
    polish = persona.get("personality_polish")
    if isinstance(polish, Mapping):
        distinctive = polish.get("distinctive_traits")
        if isinstance(distinctive, list) and distinctive:
            social_reflexes.append(
                "express traits naturally: "
                + ", ".join(str(x).strip() for x in distinctive[:3] if str(x).strip())
            )
    guardrails = list(_DEFAULT_GUARDRAILS)
    if isinstance(polish, Mapping):
        raw_guards = polish.get("tone_guardrails")
        if isinstance(raw_guards, list):
            for item in raw_guards[:3]:
                cleaned = str(item).strip()
                if cleaned and cleaned not in guardrails:
                    guardrails.append(cleaned)

    return {
        "humor_level": humor_level,
        "humor_style": humor_style,
        "sarcasm_level": sarcasm_level,
        "sarcasm_style": sarcasm_style,
        "playfulness": playfulness,
        "warmth": warmth,
        "candor": 0.75,
        "empathy": 0.75,
        "curiosity": 0.65,
        "self_deprecation": 0.20,
        "banter_openness": round(max(playfulness, humor_level) * 0.85, 2),
        "social_reflexes": social_reflexes,
        "emotional_reflexes": {
            "distress": "become steady, gentle, and practical; omit humor completely",
            "frustration": "validate the annoyance plainly without toxic positivity or unsolicited lectures",
            "celebration": "share genuine, proportionate excitement without cheesy over-praise",
            "banter": "match the user's light energy concisely without forcing a routine",
        },
        "guardrails": guardrails,
    }


def normalize_human_traits(persona: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a complete, validated human_traits profile for any persona dict."""
    data = persona if isinstance(persona, Mapping) else {}
    raw = data.get("human_traits")
    if not isinstance(raw, Mapping):
        nested = data.get("personality")
        if isinstance(nested, Mapping) and isinstance(
            nested.get("human_traits"), Mapping
        ):
            raw = nested["human_traits"]
        else:
            raw = {}

    defaults = _infer_defaults_from_legacy(data)
    result: dict[str, Any] = {}
    for key, fallback in _NUMERIC_DEFAULTS.items():
        base_default = defaults.get(key, fallback)
        result[key] = _clamp(raw.get(key, base_default), base_default)

    result["humor_style"] = (
        str(raw.get("humor_style") or defaults["humor_style"]).strip()
        or "light situational wit"
    )
    result["sarcasm_style"] = (
        str(raw.get("sarcasm_style") or defaults["sarcasm_style"]).strip()
        or "dry deadpan aimed at situations, never the user"
    )

    reflexes = raw.get("social_reflexes")
    if isinstance(reflexes, (list, tuple)):
        result["social_reflexes"] = [
            str(item).strip() for item in reflexes if str(item).strip()
        ][:4]
    else:
        result["social_reflexes"] = list(defaults["social_reflexes"])

    raw_emotional = raw.get("emotional_reflexes")
    merged_emotional = dict(defaults["emotional_reflexes"])
    if isinstance(raw_emotional, Mapping):
        for mood_key in ("distress", "frustration", "celebration", "banter"):
            val = str(raw_emotional.get(mood_key) or "").strip()
            if val:
                merged_emotional[mood_key] = val
    result["emotional_reflexes"] = merged_emotional

    raw_guards = raw.get("guardrails")
    if isinstance(raw_guards, (list, tuple)):
        cleaned_guards = [str(item).strip() for item in raw_guards if str(item).strip()]
        result["guardrails"] = cleaned_guards[:5] or list(defaults["guardrails"])
    else:
        result["guardrails"] = list(defaults["guardrails"])

    return result


def is_wit_restrained(user_text: str, runtime: Mapping[str, Any]) -> bool:
    """Return True whenever humor, sarcasm, and teasing must be suppressed."""
    return bool(
        runtime.get("mode") in {"urgent", "professional"}
        or runtime.get("user_emotion") == "distress"
        or runtime.get("interaction_kind") in {"command", "correction"}
        or _SENSITIVE_OR_SERIOUS_RE.search(str(user_text or ""))
    )


def _apply_user_override(base: float, pref: str | None) -> float:
    setting = str(pref or "default").strip().casefold()
    if setting == "off":
        return 0.0
    if setting == "low":
        return round(min(base, 0.20), 2)
    if setting == "high":
        return round(min(0.90, max(base + 0.20, 0.55)), 2)
    return base


def effective_traits(
    persona: Mapping[str, Any] | None,
    runtime: Mapping[str, Any] | None,
    user_text: str = "",
) -> dict[str, Any]:
    """Compute turn-calibrated human traits combining persona, mood, trust, and user overrides."""
    traits = normalize_human_traits(persona)
    rt = runtime if isinstance(runtime, Mapping) else {}
    text = str(user_text or "")

    restrained = is_wit_restrained(text, rt)
    emotion = str(rt.get("user_emotion") or "neutral")
    trust = str(rt.get("trust_signal") or "new")
    banter_invited = bool(emotion == "banter" or _EXPLICIT_BANTER_RE.search(text))
    sarcasm_invited = bool(_EXPLICIT_SARCASM_INVITE_RE.search(text))

    humor = _apply_user_override(traits["humor_level"], rt.get("adaptation_humor"))
    sarcasm = _apply_user_override(
        traits["sarcasm_level"], rt.get("adaptation_sarcasm")
    )
    playfulness = traits["playfulness"]
    warmth = traits["warmth"]
    banter = traits["banter_openness"]

    # Guarded/formal personas naturally warm up slightly over sustained trust.
    if trust == "high":
        warmth = min(1.0, round(warmth + 0.10, 2))
        banter = min(1.0, round(banter + 0.08, 2))
    elif trust == "medium":
        warmth = min(1.0, round(warmth + 0.05, 2))

    if restrained:
        humor = 0.0
        sarcasm = 0.0
        playfulness = 0.0
        banter = 0.0
    elif emotion == "frustration":
        # Venting gets solidarity first; at most subtle dry irony about the situation.
        humor = round(min(humor, 0.25), 2)
        sarcasm = round(min(sarcasm, 0.20), 2)
        playfulness = round(min(playfulness, 0.15), 2)
    elif banter_invited or sarcasm_invited:
        if humor > 0 or banter_invited:
            humor = min(
                0.95, round(max(humor + 0.15, 0.35 if banter_invited else humor), 2)
            )
        if sarcasm_invited and str(rt.get("adaptation_sarcasm") or "default") != "off":
            sarcasm = min(0.90, round(max(sarcasm + 0.20, 0.45), 2))
        elif banter_invited and sarcasm > 0:
            sarcasm = min(0.90, round(sarcasm + 0.10, 2))
        playfulness = min(0.95, round(playfulness + 0.15, 2))
    elif rt.get("interaction_kind") == "explanation" and emotion == "technical":
        # Keep technical answers clear and high-signal; dry wit stays light.
        humor = round(humor * 0.6, 2)
        sarcasm = round(sarcasm * 0.5, 2)
        playfulness = round(playfulness * 0.5, 2)

    return {
        **traits,
        "effective_humor": humor,
        "effective_sarcasm": sarcasm,
        "effective_playfulness": playfulness,
        "effective_warmth": warmth,
        "effective_banter": banter,
        "restrained": restrained,
        "banter_invited": banter_invited,
        "sarcasm_invited": sarcasm_invited,
    }


def _level_word(score: float) -> str:
    if score <= 0.05:
        return "off"
    if score < 0.30:
        return "subtle"
    if score < 0.55:
        return "moderate"
    if score < 0.78:
        return "lively"
    return "high"


def build_voice_line(persona: Mapping[str, Any] | None) -> str:
    """Build a persona-authentic compact '- Voice: ...' line from persona config."""
    data = persona if isinstance(persona, Mapping) else {}
    name = str(data.get("name") or "").strip()
    if name.casefold() in {"", "curie"}:
        return (
            "- Voice: warm, calm, candid, precise, and natural. Lead with the answer. "
            "Keep formatting professional and clean; use structure only when it helps."
        )
    style = data.get("response_style")
    if not isinstance(style, Mapping):
        style = {}
    tone = str(style.get("tone") or "clear, candid, and natural").strip()
    cadence = str(style.get("cadence") or "").strip()
    formality = str(style.get("formality") or "").strip()
    bits = [tone]
    if cadence:
        bits.append(f"cadence={cadence}")
    if formality:
        bits.append(f"formality={formality}")
    return (
        f"- Voice ({name}): {'; '.join(bits)}. Lead with the answer. "
        "Keep formatting clean; use structure only when it helps."
    )


def build_trait_directives(
    persona: Mapping[str, Any] | None,
    runtime: Mapping[str, Any] | None,
    user_text: str = "",
    *,
    compact: bool = False,
) -> list[str]:
    """Generate concise, persona-specific humor, sarcasm, and human-trait rules for this turn."""
    data = persona if isinstance(persona, Mapping) else {}
    rt = runtime if isinstance(runtime, Mapping) else {}
    eff = effective_traits(data, rt, user_text)
    name = str(data.get("name") or "Assistant").strip() or "Assistant"
    emotion = str(rt.get("user_emotion") or "neutral")
    directives: list[str] = []

    if eff["restrained"]:
        directives.append(
            f"- {name} traits (restrained turn): omit sarcasm, jokes, and teasing; "
            f"stay clear, grounded, and direct. {eff['emotional_reflexes']['distress']}"
            if emotion == "distress"
            else f"- {name} traits (restrained turn): omit sarcasm, jokes, and teasing; "
            "stay clear, grounded, and direct."
        )
        return directives

    humor_word = _level_word(eff["effective_humor"])
    sarcasm_word = _level_word(eff["effective_sarcasm"])
    play_word = _level_word(eff["effective_playfulness"])
    warmth_word = _level_word(eff["effective_warmth"])
    candor_word = _level_word(eff["candor"])

    trait_parts = [f"warmth={warmth_word}", f"candor={candor_word}"]
    if humor_word != "off":
        trait_parts.append(f"humor={humor_word} ({eff['humor_style']})")
    else:
        trait_parts.append("humor=off")
    if sarcasm_word != "off":
        trait_parts.append(f"sarcasm={sarcasm_word} ({eff['sarcasm_style']})")
    else:
        trait_parts.append("sarcasm=off")
    if play_word not in {"off", "subtle"}:
        trait_parts.append(f"playfulness={play_word}")

    directives.append(
        f"- {name} human traits: {'; '.join(trait_parts)}. "
        "Let these come through naturally in phrasing and rhythm—never announce or force them."
    )

    # Mood-specific human reflex
    reflex_key = None
    if emotion == "frustration":
        reflex_key = "frustration"
    elif emotion == "celebratory":
        reflex_key = "celebration"
    elif eff["banter_invited"] or eff["sarcasm_invited"]:
        reflex_key = "banter"
    if reflex_key and eff["emotional_reflexes"].get(reflex_key):
        directives.append(
            f"- {name} mood reflex ({reflex_key}): {eff['emotional_reflexes'][reflex_key]}."
        )

    if not compact:
        if eff["social_reflexes"]:
            directives.append(
                f"- {name} natural habits: "
                + "; ".join(eff["social_reflexes"][:3])
                + "."
            )
        if eff["guardrails"]:
            directives.append(
                f"- {name} trait boundaries: " + "; ".join(eff["guardrails"][:3]) + "."
            )
    else:
        # Compact path keeps one crisp habit + non-negotiable guardrail line.
        habit = eff["social_reflexes"][0] if eff["social_reflexes"] else ""
        guard = eff["guardrails"][0] if eff["guardrails"] else _DEFAULT_GUARDRAILS[0]
        if habit:
            directives.append(f"- {name} style & boundary: {habit}; {guard}.")
        else:
            directives.append(f"- {name} trait boundary: {guard}.")

    return directives


def build_live_trait_summary(
    persona: Mapping[str, Any] | None,
    runtime: Mapping[str, Any] | None,
    user_text: str = "",
) -> str:
    """Single-line spoken-turn trait hint for live/voice prompt directives."""
    eff = effective_traits(persona, runtime, user_text)
    if eff["restrained"]:
        return "Be clear, grounded, and direct. Omit humor, sarcasm, and teasing this turn."
    humor_word = _level_word(eff["effective_humor"])
    sarcasm_word = _level_word(eff["effective_sarcasm"])
    parts = []
    if humor_word != "off":
        parts.append(f"{humor_word} humor ({eff['humor_style']})")
    if sarcasm_word != "off":
        parts.append(f"{sarcasm_word} sarcasm ({eff['sarcasm_style']})")
    if not parts:
        return "Keep delivery natural, calm, and clear; omit jokes this turn."
    return (
        f"Wit is optional; natural {', '.join(parts)} is welcome when earned—aimed at situations, "
        "never mocking the user or forcing affection."
    )
