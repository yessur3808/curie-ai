"""Evidence-based, bounded presentation adaptation for each user."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import logging
import os
import re
from typing import Any

logger = logging.getLogger(__name__)

_MIN_IMPLICIT_SAMPLES = 3
_DEFAULTS = {
    "verbosity": "balanced",
    "tone": "warm",
    "humor": "default",
    "sarcasm": "default",
    "notification_cadence_hours": 24,
    "research_depth": "balanced",
    "response_layout": "adaptive",
    "preferred_tools": [],
    "voice_reply": False,
    "voice_reply_channels": {},
    "voice_quiet_channels": [],
    "voice_speed": "normal",
    "voice_warmth": "gentle",
    "voice_expressiveness": "balanced",
    "voice_profile": "soft",
    "voice_accent": "subtle",
    "custom_voice_consent": False,
    "custom_voice_reference": "",
}
_ALLOWED = {
    "verbosity": {"concise", "balanced", "detailed"},
    "tone": {"warm", "neutral", "professional"},
    "humor": {"off", "low", "default", "high"},
    "sarcasm": {"off", "low", "default", "high"},
    "research_depth": {"quick", "balanced", "deep"},
    "response_layout": {"adaptive", "structured"},
    "voice_speed": {"slow", "normal", "fast"},
    "voice_warmth": {"neutral", "gentle", "warm"},
    "voice_expressiveness": {"calm", "balanced", "expressive"},
    "voice_profile": {"clear", "soft", "expressive", "french", "custom"},
    "voice_accent": {"neutral", "subtle", "strong"},
}
_PROTECTED = re.compile(
    r"\b(?:race|ethnicity|religion|sexual orientation|gender identity|disability|"
    r"medical condition|political affiliation|union membership|genetic|biometric)\b",
    re.I,
)
_TOO_LONG = re.compile(
    r"\b(?:too long|too verbose|be shorter|more concise|tldr)\b", re.I
)
_TOO_SHORT = re.compile(
    r"\b(?:too short|more detail|be more detailed|expand on that)\b", re.I
)
_WRONG = re.compile(
    r"\b(?:wrong answer|that's wrong|that is wrong|incorrect|you got that wrong)\b",
    re.I,
)
_CORRECTION = re.compile(r"\b(?:actually|correction|i meant|use this instead)\b", re.I)
_STYLE = re.compile(
    r"\buse (?:a |this )?(warm|neutral|professional) (?:tone|style)\b", re.I
)
_MORE_SARCASM = re.compile(
    r"\b(?:more sarcastic|more sarcasm|turn up (?:the )?sarcasm|use more sarcasm)\b",
    re.I,
)
_LESS_SARCASM = re.compile(
    r"\b(?:less sarcastic|less sarcasm|tone down (?:the )?sarcasm)\b", re.I
)
_NO_SARCASM = re.compile(
    r"\b(?:no sarcasm|stop being sarcastic|cut (?:the )?sarcasm|drop (?:the )?sarcasm)\b",
    re.I,
)
_MORE_HUMOR = re.compile(
    r"\b(?:more humor|be funnier|more playful|use more humor|lighten up)\b", re.I
)
_LESS_HUMOR = re.compile(
    r"\b(?:less humor|tone down (?:the )?humor|be more serious)\b", re.I
)
_NO_HUMOR = re.compile(r"\b(?:no jokes|no humor|stop joking)\b", re.I)
_STRUCTURED = re.compile(
    r"\b(?:format|structure)\b.{0,60}\b(?:cleaner|better|clearly|bullets?|tables?)\b|"
    r"\buse\b.{0,40}\b(?:bullets?|tables?)\b.{0,40}\b(?:when needed|as needed|where useful)\b",
    re.I,
)
_COMMAND = re.compile(
    r"^/?adaptation(?:\s+(inspect|pause|resume|set))?(?:\s+(.*))?$", re.I
)
_RESET = re.compile(r"^/?reset_preferences(?:\s+([a-z_]+))?$", re.I)
_VOICE_COMMAND = re.compile(
    r"^(?:/voice(?:\s+(on|off|status))?|(?:please\s+)?reply\s+(?:to\s+me\s+)?with\s+voice|"
    r"(?:please\s+)?(?:send|give)\s+me\s+(?:a\s+)?voice\s+(?:message|note)|"
    r"(?:please\s+)?(?:respond|answer)\s+(?:to\s+me\s+)?(?:in|with)\s+(?:a\s+)?voice\s+(?:message|note)|"
    r"(?:stop|disable|turn\s+off)\s+voice\s+repl(?:y|ies))$",
    re.I,
)
_TEXT_MODE_REQUEST = re.compile(
    r"\b(?:reply|respond|answer|explain|write|send)(?:\s+(?:it|that|this))?(?:\s+to\s+me)?\s+"
    r"(?:in|as)\s+(?:plain\s+)?text\b|\btext(?:\s+reply|\s+response)?\s+only\b|"
    r"\b(?:switch|change|go)(?:\s+back)?\s+to\s+(?:plain\s+)?text(?:\s+mode)?\b|"
    r"\b(?:stop|disable|turn\s+off)\s+(?:sending\s+(?:me\s+)?)?(?:voice|audio)(?:\s+(?:replies|messages|notes))?\b|"
    r"\bno\s+(?:more\s+)?(?:voice|audio)\s+(?:replies|messages|notes)\b|"
    r"\b(?:do not|don't|don’t)\s+(?:send|use)\s+(?:me\s+)?(?:any\s+)?(?:voice|audio)\b",
    re.I,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _database():
    from memory import database

    return database.mongo_db


def _load(owner_id: str) -> dict:
    if not os.getenv("MONGODB_URI"):
        from memory.local_store import get_adaptation_profile

        stored = get_adaptation_profile(owner_id)
    else:
        stored = _database().adaptation_profiles.find_one({"owner_id": owner_id}) or {}
    return {
        "owner_id": owner_id,
        "version": int(stored.get("version", 0)),
        "enabled": stored.get("enabled", True),
        "preferences": {**_DEFAULTS, **stored.get("preferences", {})},
        "history": list(stored.get("history", []))[-50:],
        "updated_at": stored.get("updated_at"),
    }


def _save(profile: dict) -> None:
    if not os.getenv("MONGODB_URI"):
        from memory.local_store import save_adaptation_profile

        save_adaptation_profile(profile["owner_id"], profile)
        return
    _database().adaptation_profiles.update_one(
        {"owner_id": profile["owner_id"]}, {"$set": profile}, upsert=True
    )


def _event(owner_id: str, signal: str, details: dict) -> None:
    document = {**details, "recorded_at": _now()}
    if not os.getenv("MONGODB_URI"):
        from memory.local_store import add_adaptation_event

        add_adaptation_event(owner_id, signal, document)
        return
    _database().adaptation_events.insert_one(
        {"owner_id": owner_id, "signal": signal, **document}
    )


def _events(owner_id: str, signal: str) -> list[dict]:
    if not os.getenv("MONGODB_URI"):
        from memory.local_store import list_adaptation_events

        return list_adaptation_events(owner_id, signal)
    return list(
        _database()
        .adaptation_events.find({"owner_id": owner_id, "signal": signal})
        .limit(100)
    )


def get_preferences(owner_id: str, channel: str | None = None) -> dict:
    profile = _load(str(owner_id))
    preferences = (
        dict(profile["preferences"]) if profile["enabled"] else dict(_DEFAULTS)
    )
    if not profile["enabled"]:
        return preferences
    try:
        from memory.self_learning import get_active_configurations

        active_configurations = get_active_configurations(str(owner_id))
        for setting in _DEFAULTS:
            promoted = active_configurations.get(f"preference.{setting}")
            if promoted is not None:
                preferences[setting] = promoted
        if channel:
            from memory.self_learning import get_session_adaptation

            session = get_session_adaptation(str(owner_id), str(channel))
            if session.get("response_length"):
                preferences["verbosity"] = session["response_length"]
    except Exception as exc:
        logger.debug("Controlled adaptation overlay unavailable: %s", exc)
    return preferences


def get_adaptation_state(owner_id: str) -> dict:
    """Return the versioned state for services that must distinguish defaults."""
    return _load(str(owner_id))


def text_reply_requested(text: str) -> bool:
    """Recognize explicit text delivery instructions, excluding negated switches."""
    text = str(text or "")
    for match in _TEXT_MODE_REQUEST.finditer(text):
        prefix = text[max(0, match.start() - 35) : match.start()]
        if not re.search(
            r"\b(?:don't|don’t|do not|never)\s+(?:please\s+)?$", prefix, re.I
        ):
            return True
    return False


def apply_voice_modality_preference(
    owner_id: str, text: str, channel: str | None = None
) -> bool | None:
    """Persist an explicit embedded text/voice request without consuming its task."""
    if not channel or not text_reply_requested(text):
        return None
    overrides = dict(_load(owner_id)["preferences"].get("voice_reply_channels", {}))
    overrides[channel] = False
    _set(owner_id, "voice_reply_channels", overrides, "explicit:text_mode_request")
    return False


def _set(
    owner_id: str,
    setting: str,
    value: Any,
    source: str,
    *,
    evidence_event_ids: list[str] | None = None,
) -> dict:
    profile = _load(owner_id)
    before = profile["preferences"].get(setting)
    if before == value:
        return profile
    event_ids = list(evidence_event_ids or [])
    if not event_ids:
        try:
            from memory.self_learning import record_learning_event

            event = record_learning_event(
                str(owner_id),
                "explicit_preference",
                metadata={
                    "setting": setting,
                    "source": source,
                    "before": before,
                    "after": value,
                },
            )
            event_ids.append(event["id"])
        except Exception as exc:
            logger.debug("Preference provenance event unavailable: %s", exc)
    profile["version"] += 1
    profile["preferences"][setting] = value
    profile["history"].append(
        {
            "version": profile["version"],
            "setting": setting,
            "before": before,
            "after": value,
            "source": source,
            "level": 1,
            "evidence_event_ids": event_ids,
            "created_at": _now(),
        }
    )
    profile["updated_at"] = _now()
    _save(profile)
    return profile


def set_voice_preference(owner_id: str, setting: str, value: str) -> dict:
    """Validate and persist one user-visible voice setting."""
    if setting not in {
        "voice_speed",
        "voice_warmth",
        "voice_expressiveness",
        "voice_profile",
        "voice_accent",
    }:
        raise ValueError(f"Unknown voice setting: {setting}")
    normalized = str(value).strip().casefold()
    if normalized not in _ALLOWED[setting]:
        raise ValueError(f"Choose one of: {', '.join(sorted(_ALLOWED[setting]))}.")
    return _set(owner_id, setting, normalized, "explicit:voice_setting")


def set_custom_voice_consent(owner_id: str, consent: bool) -> dict:
    """Persist explicit consent for owner-scoped voice-reference processing."""
    return _set(
        owner_id,
        "custom_voice_consent",
        bool(consent),
        "explicit:custom_voice_consent",
    )


def set_custom_voice_reference(owner_id: str, path: str) -> dict:
    """Store only a local owner-scoped reference path after explicit consent."""
    profile = _load(owner_id)
    if not profile["preferences"].get("custom_voice_consent"):
        raise PermissionError("Custom voice consent is required before enrollment.")
    return _set(
        owner_id,
        "custom_voice_reference",
        str(path),
        "explicit:custom_voice_enrollment",
    )


def record_explicit_feedback(owner_id: str, text: str) -> dict | None:
    """Record direct presentation feedback; never derive sensitive traits."""
    if not owner_id or not text or _PROTECTED.search(text):
        return None
    signal, setting, value = None, None, None
    if _TOO_LONG.search(text):
        signal, setting, value = "too_long", "verbosity", "concise"
    elif _TOO_SHORT.search(text):
        signal, setting, value = "too_short", "verbosity", "detailed"
    elif _STRUCTURED.search(text):
        signal, setting, value = "structured_layout", "response_layout", "structured"
    elif _NO_SARCASM.search(text):
        signal, setting, value = "sarcasm_preference", "sarcasm", "off"
    elif _LESS_SARCASM.search(text):
        signal, setting, value = "sarcasm_preference", "sarcasm", "low"
    elif _MORE_SARCASM.search(text):
        signal, setting, value = "sarcasm_preference", "sarcasm", "high"
    elif _NO_HUMOR.search(text):
        signal, setting, value = "humor_preference", "humor", "off"
    elif _LESS_HUMOR.search(text):
        signal, setting, value = "humor_preference", "humor", "low"
    elif _MORE_HUMOR.search(text):
        signal, setting, value = "humor_preference", "humor", "high"
    else:
        style = _STYLE.search(text)
        if style:
            signal, setting, value = "style_request", "tone", style.group(1).casefold()
        elif _WRONG.search(text):
            signal = "wrong"
        elif _CORRECTION.search(text):
            signal = "correction"
    if not signal:
        return None
    text_hash = hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()
    _event(
        owner_id,
        signal,
        {"explicit": True, "text_hash": text_hash, "character_count": len(text)},
    )
    event_ids: list[str] = []
    try:
        from memory.self_learning import record_learning_event

        event = record_learning_event(
            str(owner_id),
            "explicit_correction",
            text=text,
            metadata={"signal": signal, "setting": setting, "value": value},
        )
        event_ids.append(event["id"])
    except Exception as exc:
        logger.debug("Explicit learning event unavailable: %s", exc)
    if setting:
        profile = _set(
            owner_id,
            setting,
            value,
            f"explicit:{signal}",
            evidence_event_ids=event_ids,
        )
        return dict(profile["preferences"])
    return get_preferences(owner_id)


def record_explicit_event(owner_id: str, signal: str, text: str = "") -> bool:
    """Record a bounded explicit outcome without deriving personal attributes."""
    allowed = {"correction", "wrong", "proactive_rejection", "accepted_action"}
    if signal not in allowed or _PROTECTED.search(text):
        return False
    _event(
        owner_id,
        signal,
        {
            "explicit": True,
            "text_hash": hashlib.sha256(
                text.encode("utf-8", errors="ignore")
            ).hexdigest(),
            "character_count": len(text),
        },
    )
    try:
        from memory.self_learning import record_learning_event

        source = {
            "correction": "explicit_correction",
            "wrong": "negative_feedback",
            "proactive_rejection": "topic_rejected",
            "accepted_action": "positive_feedback",
        }[signal]
        record_learning_event(
            str(owner_id), source, text=text, metadata={"signal": signal}
        )
    except Exception as exc:
        logger.debug("Explicit outcome provenance unavailable: %s", exc)
    return True


def record_operational_signal(
    owner_id: str,
    signal: str,
    *,
    tool: str = "",
    latency_ms: float | None = None,
) -> dict:
    """Apply only bounded changes after repeated owner-scoped operational evidence."""
    allowed = {
        "regeneration",
        "tool_failure",
        "abandonment",
        "response_time",
        "accepted_action",
    }
    if signal not in allowed:
        raise ValueError(f"Unsupported adaptation signal: {signal}")
    details = {"explicit": False, "tool": tool[:64]}
    if latency_ms is not None:
        details["latency_ms"] = max(0.0, min(float(latency_ms), 300_000.0))
    _event(owner_id, signal, details)
    if signal != "response_time":
        try:
            from memory.self_learning import record_learning_event

            record_learning_event(
                str(owner_id),
                "operational_signal",
                metadata={"signal": signal, **details},
            )
        except Exception as exc:
            logger.debug("Operational learning event unavailable: %s", exc)
    samples = _events(owner_id, signal)
    profile = _load(owner_id)
    if not profile["enabled"] or len(samples) < _MIN_IMPLICIT_SAMPLES:
        return dict(profile["preferences"])
    try:
        from memory.self_learning import (
            list_learning_events,
            propose_low_risk_candidate,
        )

        evidence = [
            item["id"]
            for item in list_learning_events(str(owner_id), "operational_signal")
            if item.get("metadata", {}).get("signal") == signal
            and (not tool or item.get("metadata", {}).get("tool") == tool)
        ][-_MIN_IMPLICIT_SAMPLES:]
        setting, value, behavior, metric = None, None, "", ""
        if signal == "abandonment":
            setting, value = "verbosity", "concise"
            behavior = "Prefer concise responses for this owner"
            metric = "conversation_abandonment_rate"
        elif signal == "regeneration":
            setting, value = "research_depth", "deep"
            behavior = "Use deeper research when this owner requests analysis"
            metric = "response_regeneration_rate"
        elif signal in {"tool_failure", "accepted_action"} and tool:
            matching = [item for item in samples if item.get("tool") == tool]
            if len(matching) >= _MIN_IMPLICIT_SAMPLES:
                tools = list(profile["preferences"].get("preferred_tools", []))
                if signal == "accepted_action" and tool not in tools:
                    value = [*tools, tool][-10:]
                else:
                    value = [item for item in tools if item != tool]
                setting = "preferred_tools"
                behavior = f"Adjust presentation preference for the {tool} tool"
                metric = "tool_outcome_rate"
        if setting and len(evidence) >= _MIN_IMPLICIT_SAMPLES:
            propose_low_risk_candidate(
                str(owner_id),
                behavior=behavior,
                problem=f"Repeated {signal} signals suggest a low-risk preference",
                event_ids=evidence,
                config_key=f"preference.{setting}",
                value=value,
                metric=metric,
            )
    except Exception as exc:
        logger.debug("Low-risk learning candidate unavailable: %s", exc)
    return dict(profile["preferences"])


def handle_adaptation_command(
    owner_id: str, text: str, channel: str | None = None
) -> str | None:
    voice = _VOICE_COMMAND.fullmatch(text.strip())
    if voice:
        requested = (voice.group(1) or "").casefold()
        if not requested:
            requested = (
                "off" if re.search(r"\b(?:stop|disable|off)\b", text, re.I) else "on"
            )
        if requested == "status":
            preferences = _load(owner_id)["preferences"]
            overrides = preferences.get("voice_reply_channels", {})
            enabled = bool(overrides.get(channel, preferences.get("voice_reply")))
            scope = f" on {channel}" if channel else ""
            return f"Voice replies are {'on' if enabled else 'off'}{scope}."
        if channel:
            overrides = dict(
                _load(owner_id)["preferences"].get("voice_reply_channels", {})
            )
            overrides[channel] = requested == "on"
            _set(owner_id, "voice_reply_channels", overrides, "explicit:voice_command")
            state = "enabled" if requested == "on" else "disabled"
            return f"Voice replies are now {state} on {channel}."
        profile = _set(
            owner_id, "voice_reply", requested == "on", "explicit:voice_command"
        )
        return f"Voice replies are now {'on' if profile['preferences']['voice_reply'] else 'off'}."
    reset = _RESET.fullmatch(text.strip())
    if reset:
        setting = reset.group(1)
        if setting and setting not in _DEFAULTS:
            return f"Unknown adaptation setting `{setting}`."
        try:
            from memory.self_learning import disable_configuration

            reset_settings = [setting] if setting else list(_DEFAULTS)
            for reset_setting in reset_settings:
                disable_configuration(
                    str(owner_id),
                    f"preference.{reset_setting}",
                    reason="explicit preference reset",
                )
        except Exception as exc:
            logger.warning("Promoted preference reset failed: %s", exc)
            return (
                "I couldn't safely reset the promoted preference. Nothing was changed."
            )
        if setting:
            _set(owner_id, setting, _DEFAULTS[setting], "explicit:reset")
        else:
            if not os.getenv("MONGODB_URI"):
                from memory.local_store import reset_adaptation

                reset_adaptation(owner_id)
            else:
                _database().adaptation_profiles.delete_one({"owner_id": owner_id})
                _database().adaptation_events.delete_many({"owner_id": owner_id})
        return "Adaptation preferences reset."
    match = _COMMAND.fullmatch(text.strip())
    if not match:
        return None
    action, argument = (match.group(1) or "inspect").casefold(), (
        match.group(2) or ""
    ).strip()
    profile = _load(owner_id)
    if action in {"pause", "resume"}:
        before = bool(profile["enabled"])
        event_ids: list[str] = []
        try:
            from memory.self_learning import record_learning_event

            event = record_learning_event(
                str(owner_id),
                "explicit_preference",
                metadata={
                    "setting": "adaptation_enabled",
                    "before": before,
                    "after": action == "resume",
                },
            )
            event_ids.append(event["id"])
        except Exception as exc:
            logger.debug("Adaptation-state provenance unavailable: %s", exc)
        profile["enabled"] = action == "resume"
        profile["version"] += 1
        profile["history"].append(
            {
                "version": profile["version"],
                "setting": "adaptation_enabled",
                "before": before,
                "after": profile["enabled"],
                "source": f"explicit:{action}",
                "level": 1,
                "evidence_event_ids": event_ids,
                "created_at": _now(),
            }
        )
        profile["updated_at"] = _now()
        _save(profile)
        return f"Adaptation {'resumed' if profile['enabled'] else 'paused'}."
    if action == "set":
        parts = argument.split(None, 1)
        if len(parts) != 2:
            return "Use `/adaptation set <setting> <value>`."
        setting, raw = parts[0].casefold(), parts[1].strip()
        if setting in _ALLOWED and raw.casefold() in _ALLOWED[setting]:
            value: Any = raw.casefold()
        elif setting == "notification_cadence_hours":
            try:
                value = max(1, min(int(raw), 168))
            except ValueError:
                return "Notification cadence must be between 1 and 168 hours."
        elif setting == "preferred_tools":
            from agent.tooling import get_runtime_registry

            value = list(
                dict.fromkeys(item.strip() for item in raw.split(",") if item.strip())
            )[:10]
            unknown = set(value) - set(get_runtime_registry().names())
            if unknown:
                return f"Unknown registered tools: {', '.join(sorted(unknown))}."
        elif setting == "voice_reply" and raw.casefold() in {
            "on",
            "off",
            "true",
            "false",
        }:
            value = raw.casefold() in {"on", "true"}
        else:
            return f"Invalid value for adaptation setting `{setting}`."
        profile = _set(owner_id, setting, value, "explicit:command")
        return f"Set `{setting}` to `{profile['preferences'][setting]}` (version {profile['version']})."
    return json.dumps(profile, default=str, indent=2)
