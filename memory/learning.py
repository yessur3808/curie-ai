# memory/learning.py
"""
Proactive filtered learning & enhancement system.

Automatically extracts user preferences, habits, and useful context from
conversations and persists them in the user's MongoDB profile.  Only
*high-signal* facts are stored; noise is filtered out.

How it works
------------
1. After every assistant turn, ``learn_from_exchange()`` is called with the
   latest (user_message, assistant_reply) pair.
2. A set of lightweight regex heuristics run first to decide whether the
   exchange *could* contain learnable facts (fast path).
3. If heuristics match, a short LLM prompt is used to extract structured
   facts as a JSON dict (slow path — only triggered for relevant messages).
4. Extracted facts are merged into the user's profile via ``UserManager``.

Stored fact categories
----------------------
- ``name``                 – preferred name / nickname
- ``timezone``             – user's timezone
- ``language``             – preferred language
- ``location``             – home city / country
- ``interests``            – list of topics they enjoy
- ``dietary_preferences``  – vegetarian, vegan, allergies, …
- ``occupation``           – job or field of work
- ``travel_style``         – budget / luxury / backpacker
- ``reminders_preference`` – how they like to be reminded
- (any other key the LLM deems relevant)

Environment variables
---------------------
ENABLE_LEARNING           Enable/disable the learning system (default: true)
LEARNING_LLM_PROVIDER     Provider to use for extraction (default: same priority as chat)
LEARNING_MAX_FACTS        Max facts to store per user (default: 50)
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

_ENABLED = os.getenv("ENABLE_LEARNING", "true").strip().lower() != "false"
_MAX_FACTS = int(os.getenv("LEARNING_MAX_FACTS", "50"))

# ---------------------------------------------------------------------------
# Fast-path heuristics — only run LLM when these match
# ---------------------------------------------------------------------------

# Identity / location facts (who the user is and where they are)
_SIGNAL_IDENTITY = r"my name is|i am|i'm|call me|i live in|i'm from|i'm a"

# Preference facts (what the user likes/dislikes)
_SIGNAL_PREFERENCES = (
    r"i love|i like|i enjoy|i prefer|i hate|i dislike|i don't like|"
    r"i'm vegetarian|i'm vegan|i'm allergic"
)

# Habit / routine facts (patterns in the user's daily life)
_SIGNAL_HABITS = (
    r"i usually|i always|i never|i wake up at|i go to bed at|"
    r"i work from|i finish at|remind me (every|each|daily|weekly|morning|evening)"
)

# Professional / contextual facts
_SIGNAL_CONTEXT = (
    r"i work (as|in|at)|my timezone|my location|i speak|my language|"
    r"i travel|i visit|i have (?:a|an|my) trip|my upcoming trip|i(?:'m| am) travelling|"
    r"i(?:'m| am) traveling|my job|my occupation|my hobby|my hobbies"
)

_SIGNAL_PATTERNS = re.compile(
    r"\b("
    + "|".join([_SIGNAL_IDENTITY, _SIGNAL_PREFERENCES, _SIGNAL_HABITS, _SIGNAL_CONTEXT])
    + r")\b",
    re.IGNORECASE,
)

_NOISE_PATTERNS = re.compile(
    r"\b(what is|how do|can you|please|thanks|thank you|ok|okay|yes|no|"
    r"sure|alright|great|nice|good|bad|help|assist)\b",
    re.IGNORECASE,
)


def _should_attempt_extraction(user_message: str) -> bool:
    """Quick heuristic: return True if the message might contain learnable facts."""
    if not _SIGNAL_PATTERNS.search(user_message):
        return False
    # Exclude very short or purely noise messages
    words = user_message.split()
    if len(words) < 4:
        return False
    return True


# ---------------------------------------------------------------------------
# LLM-based fact extractor
# ---------------------------------------------------------------------------

_EXTRACTION_PROMPT = """\
You are a fact-extraction assistant. Read the user message below and extract any \
personal facts, preferences, or useful context that would help a personal assistant \
remember things about this user.

Return ONLY a valid JSON object mapping fact names (snake_case strings) to values. \
If there are no learnable facts, return an empty JSON object {{}}.

Rules:
- Only extract facts that are explicitly stated, never infer or assume.
- Keep values concise (max 100 chars each).
- Use lists for multi-valued facts (interests, dietary_preferences, etc.).
- Allowed fact keys: name, timezone, language, location, interests,
  dietary_preferences, occupation, travel_style, reminders_preference,
  wake_time, sleep_time, work_hours, hobbies, and any clearly personal fact.
- Do NOT extract: questions, commands, complaints, generic statements.

User message:
\"\"\"{message}\"\"\"

JSON only, no commentary:
"""


def _extract_facts_via_llm(user_message: str) -> dict:
    """
    Use the LLM to extract structured facts from the user message.
    Returns a dict (may be empty).
    """
    sanitized = str(user_message or "")[:500].replace('"""', "'''")
    prompt = _EXTRACTION_PROMPT.format(message=sanitized)

    raw: Optional[str] = None
    try:
        from llm.providers import ask_best_provider  # noqa: PLC0415

        # max_tokens=256 is intentional here: the extraction prompt requests a
        # compact JSON object, and a generous token budget risks verbose output
        # that is harder to parse and wastes context space.
        raw = ask_best_provider(prompt, temperature=0.1, max_tokens=256)
    except Exception:
        pass

    if raw is None:
        try:
            from llm import manager as llm_manager  # noqa: PLC0415

            raw = llm_manager.ask_llm(prompt, temperature=0.1, max_tokens=256)
        except Exception:
            pass

    if not raw:
        return {}

    # Extract the first balanced JSON object from the response (supports nested structures)
    start = raw.find("{")
    if start < 0:
        return {}

    try:
        facts, _ = json.JSONDecoder().raw_decode(raw[start:])
        if not isinstance(facts, dict):
            return {}
        # Sanitise: ensure all keys/values are reasonable types
        _PRIMITIVE_TYPES = (str, int, float, bool)
        clean: dict = {}
        for k, v in facts.items():
            if not isinstance(k, str) or not k.strip():
                continue
            if "." in k or k.strip().startswith("$"):
                continue
            key = re.sub(r"[^a-z0-9_]", "_", k.strip().lower())[:50].strip("_")
            if not key or key in _PROTECTED_KEYS:
                continue
            if isinstance(v, _PRIMITIVE_TYPES):
                clean[key] = v
            elif isinstance(v, list):
                # Only keep lists whose every element is a primitive type
                if all(isinstance(item, _PRIMITIVE_TYPES) for item in v):
                    clean[key] = v
                # Silently drop lists that contain complex/nested objects
        return clean
    except (json.JSONDecodeError, ValueError):
        return {}


# ---------------------------------------------------------------------------
# Fact guard — prevent over-writing important / sensitive facts
# ---------------------------------------------------------------------------

_PROTECTED_KEYS = frozenset(
    [
        # These require explicit user action / control commands to set
        "internal_id",
        "secret_username",
        "permissions",
        "roles",
        "is_master",
        "busy",
        "memory_enabled",
        "memory_paused_channels",
        "contact_channels",
        "proactive_messaging_enabled",
        "proactive_interval_hours",
        "proactive_daily_max",
        "proactive_weekly_max",
        "proactive_quiet_hours",
        "proactive_avoid_topics",
        "proactive_opportunity_only",
        "proactive_style",
        "proactive_topic_cooldown_hours",
        "proactive_concierge_enabled",
        "proactive_categories",
        "proactive_snoozed_until",
        "proactive_delivery_channels",
        "proactive_awaiting_response",
        "proactive_rejection_count",
        "proactive_predictions_enabled",
        "proactive_last_bandit_context",
        "last_proactive_at",
        "last_proactive_generation_at",
        "proactive_count_date",
        "proactive_count_today",
        "last_user_interaction_at",
        "x_research_enabled",
        "x_research_handle",
        "x_research_browser_risk_accepted",
        "ai_scout_enabled",
        "ai_scout_cadence",
        "autonomous_learning_enabled",
        "autonomous_learning_share_enabled",
        "autonomous_news_enabled",
        "autonomous_topic_research_enabled",
        "bounded_autonomy_enabled",
        "bounded_autonomy_auto_prepare",
        "bounded_autonomy_pending_report_id",
        "self_enhancement_enabled",
        "self_enhancement_auto_prepare",
        "self_enhancement_interval_hours",
        "self_enhancement_pending_report_id",
        "self_enhancement_test_cursor",
        "open_source_contributions_enabled",
        "open_source_allow_unlicensed",
        "open_source_pending_preview_id",
        "hourly_awareness_enabled",
        "morning_weather_enabled",
        "morning_weather_time",
        "morning_weather_city",
        "morning_weather_attempt_date",
        "morning_weather_fetch_at",
        "portfolio_briefs_enabled",
        "custom_voice_reference",
        "active_project",
        "weather_updates_disabled",
        "news_updates_disabled",
        "stop_weather_news_trigger",
    ]
)

_PROTECTED_PREFIXES = (
    "_",
    "proactive_",
    "self_enhancement_",
    "bounded_autonomy_",
    "open_source_",
    "autonomous_",
    "ai_scout_",
    "morning_weather_",
    "portfolio_briefs_",
    "x_research_",
    "last_",
    "engagement_",
    "custom_voice_",
)

_PROTECTED_SUFFIXES = (
    "_enabled",
    "_disabled",
    "_pending_report_id",
    "_pending_preview_id",
    "_trigger",
    "_interval_hours",
    "_attempt_date",
    "_fetch_at",
)


def is_protected_profile_key(key: str) -> bool:
    """Return True if ``key`` is an operational/control profile key, not a personal fact."""
    norm = str(key or "").strip().casefold()
    if not norm:
        return True
    if norm in _PROTECTED_KEYS:
        return True
    if norm.startswith(_PROTECTED_PREFIXES):
        return True
    if norm.endswith(_PROTECTED_SUFFIXES):
        return True
    return False


def _filter_facts(existing: dict, new_facts: dict) -> dict:
    """
    Return only the subset of new_facts that should be merged.
    Protects operational/runtime keys and caps only personal-fact count.
    """
    merged: dict = {}
    total = sum(1 for ek in existing if not is_protected_profile_key(str(ek)))
    for k, v in new_facts.items():
        if is_protected_profile_key(str(k)):
            continue
        is_new = k not in existing
        if total >= _MAX_FACTS and is_new:
            logger.debug(
                "Skipping new fact %r — user profile at max capacity (%d)",
                k,
                _MAX_FACTS,
            )
            continue
        # For list facts, merge rather than overwrite.
        # Use list() to avoid mutating the existing list in-place.
        if isinstance(v, list) and isinstance(existing.get(k), list):
            existing_set = set(str(x) for x in existing[k])
            new_items = [x for x in v if str(x) not in existing_set]
            if new_items:
                merged[k] = list(existing[k]) + new_items
        else:
            merged[k] = v
        if is_new:
            total += 1
    return merged


_TRIP_DATE_RANGE = re.compile(
    r"\btrip\b.{0,40}?\bfrom\s+(.{1,40}?)\s+to\s+(.{1,40}?)(?:[.!?]|$)", re.I
)
_TRIP_DESTINATION = re.compile(
    r"\b(?:trip|travell?ing|flying)\s+to\s+([^,.!?]{2,80})", re.I
)
_TRIP_PURPOSE = re.compile(
    r"\b(?:it|the trip)(?:['’]s|\s+is)?\s+for\s+(.{2,100}?)(?:[.!?]|$)", re.I
)
_DESTINATION_QUESTION = re.compile(
    r"\b(?:where.{0,30}(?:going|travell?ing|trip)|destination|which\s+(?:city|country))\b",
    re.I,
)
_SHORT_CONTEXT_ANSWER = re.compile(r"[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ .'-]{1,79}")


def _history_messages(history) -> list[tuple[str, str]]:
    messages: list[tuple[str, str]] = []
    for row in history or ():
        if isinstance(row, dict):
            role, content = row.get("role"), row.get("content")
        elif isinstance(row, (list, tuple)) and len(row) >= 2:
            role, content = row[0], row[1]
        else:
            continue
        messages.append((str(role or ""), str(content or "")))
    return messages[-12:]


_CORRECTION_OR_UPDATE_CUE = re.compile(
    r"\b(?:actually|instead\s+of|no\s+longer|quit|stopped|switched\s+(?:from|to|my)|"
    r"moved\s+from|officially\s+moved|live\s+in\s+[A-Z][a-zA-Z ]{1,30}\s+now|"
    r"prefer\s+.{2,40}\s+now|changed\s+my|update\s*:)\b",
    re.I,
)
_RELOCATION_FACT = re.compile(
    r"\b(?:(?:officially\s+)?moved\s+(?:from\s+[A-Z][a-zA-Z ]{1,30}\s+)?to|"
    r"live\s+in)\s+([A-Z][a-zA-Z]{2,24}(?:\s+[A-Z][a-zA-Z]{2,24})?)\b",
)
_QUIT_OR_REPLACED_ITEM = re.compile(
    r"\b(?:quit|stopped\s+(?:drinking|eating|using)|no\s+longer\s+(?:drink|eat|like|use)|"
    r"instead\s+of)\s+([a-zA-Z][a-zA-Z0-9 \-]{2,35}?)(?:\s+(?:completely|altogether|now|entirely)\b|[.,!?;—\-]|$)",
    re.I,
)
_PREFER_NOW_FACT = re.compile(
    r"\b(?:i\s+prefer|switched\s+to)\s+([a-zA-Z][a-zA-Z0-9 \-]{2,45}?)"
    r"(?:\s+(?:now|instead)\b|[.,!?;]|$)",
    re.I,
)


def _extract_explicit_life_updates(
    user_message: str,
) -> tuple[dict[str, str], list[str]]:
    """Deterministically capture explicit relocations and preference replacements."""
    text = re.sub(r"\s+", " ", str(user_message or "")).strip()
    updates: dict[str, str] = {}
    rejected_items: list[str] = []

    reloc = _RELOCATION_FACT.search(text)
    if reloc and _CORRECTION_OR_UPDATE_CUE.search(text):
        updates["location"] = reloc.group(1).strip()

    for match in _QUIT_OR_REPLACED_ITEM.finditer(text):
        item = match.group(1).strip(" .,:;!?-\"'").casefold()
        if len(item) >= 3 and item not in rejected_items:
            rejected_items.append(item)

    pref = _PREFER_NOW_FACT.search(text)
    if pref and _CORRECTION_OR_UPDATE_CUE.search(text):
        chosen = pref.group(1).strip(" .,:;!?-\"'")
        if len(chosen) >= 3:
            updates["preferred_drink_or_item"] = chosen

    return updates, rejected_items


def _invalidate_replaced_memories(internal_id: str, rejected_items: list[str]) -> int:
    """Tombstone active personal preference memories explicitly quit or replaced."""
    if not internal_id or not rejected_items:
        return 0
    try:
        from dataclasses import replace as dc_replace
        from datetime import datetime, timezone
        from memory.service import ConfirmationState, get_memory_service

        service = get_memory_service()
        now = datetime.now(timezone.utc)
        invalidated = 0
        for rec in service.inspect(str(internal_id)):
            if not rec.active:
                continue
            val_low = str(rec.value or "").casefold()
            if any(item in val_low for item in rejected_items):
                service.repository.upsert(
                    dc_replace(
                        rec,
                        updated_at=now,
                        confirmation_state=ConfirmationState.INVALIDATED,
                        tombstone=True,
                    )
                )
                invalidated += 1
        return invalidated
    except Exception as exc:
        logger.debug("Could not invalidate replaced memories: %s", exc)
        return 0


def _extract_explicit_trip_facts(user_message: str, history=None) -> dict:
    """Extract only literal trip details, including short contextual answers."""
    clean = re.sub(r"\s+", " ", str(user_message or "")).strip()
    messages = _history_messages(history)
    recent_user = " ".join(
        content for role, content in messages if role.casefold() == "user"
    )
    has_trip_context = bool(re.search(r"\b(?:trip|travel|flight)\b", recent_user, re.I))
    facts: dict[str, str] = {}

    date_match = _TRIP_DATE_RANGE.search(clean)
    if date_match:
        facts["upcoming_trip_dates"] = (
            f"{date_match.group(1).strip()} to {date_match.group(2).strip()}"[:100]
        )

    destination_match = _TRIP_DESTINATION.search(clean)
    if destination_match:
        facts["upcoming_trip_destination"] = destination_match.group(1).strip()[:100]
    elif 1 <= len(clean.split()) <= 6 and _SHORT_CONTEXT_ANSWER.fullmatch(clean):
        recent_assistant = next(
            (
                content
                for role, content in reversed(messages)
                if role.casefold() == "assistant"
            ),
            "",
        )
        if _DESTINATION_QUESTION.search(recent_assistant):
            facts["upcoming_trip_destination"] = clean.rstrip(".!?")[:100]

    purpose_match = _TRIP_PURPOSE.search(clean)
    if purpose_match and has_trip_context:
        facts["upcoming_trip_purpose"] = purpose_match.group(1).strip()[:100]
    return facts


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def learn_from_exchange(
    internal_id: str,
    user_message: str,
    assistant_reply: str,
    *,
    source_message_id: str = "",
    source_channel: str = "unknown",
    history=None,
    last_playbook_ids=None,
) -> None:
    """
    Attempt to extract and persist learnable facts from a conversation turn.

    This function is intentionally non-blocking and exception-safe — a failure
    here must never interrupt the main chat flow.

    Parameters
    ----------
    internal_id:     Owner's internal user ID.
    user_message:    The user's latest message.
    assistant_reply: The assistant's reply (not currently used but kept for
                     future signal extraction from replies).
    """
    if not _ENABLED:
        return
    if not internal_id or not user_message:
        return
    from agent.turn_envelope import (
        contains_secret,
        is_off_the_record,
        parse_turn_envelope,
    )
    from memory.adaptive import _DO_NOT_REMEMBER

    envelope = parse_turn_envelope(user_message)
    clean_user_message = envelope.user_text
    if (
        _DO_NOT_REMEMBER.search(user_message)
        or is_off_the_record(clean_user_message)
        or contains_secret(clean_user_message)
        or contains_secret(user_message)
    ):
        return
    try:
        from services.media_ingestion import record_multimodal_memory_from_prompt

        record_multimodal_memory_from_prompt(
            internal_id,
            user_message,
            source_channel=source_channel,
            source_message_id=source_message_id,
        )
    except Exception as exc:
        logger.debug("Multimodal attachment memory indexing skipped: %s", exc)
    if not clean_user_message:
        return
    try:
        from memory.adaptive import propose_learned_ability, record_conversation_episode

        propose_learned_ability(internal_id, clean_user_message)
        record_conversation_episode(
            internal_id,
            clean_user_message,
            source_message_id=source_message_id,
            source_channel=source_channel,
        )
    except Exception as exc:
        logger.debug("Ability or episodic memory capture skipped: %s", exc)
    try:
        from memory.procedural_playbooks import capture_explicit_playbook
        from memory.learning_loop import detect_implicit_feedback

        capture_explicit_playbook(internal_id, clean_user_message)
        detect_implicit_feedback(
            internal_id,
            clean_user_message,
            history,
            last_playbook_ids=list(last_playbook_ids or ()),
        )
    except Exception as exc:
        logger.debug(
            "Procedural playbook or implicit feedback capture skipped: %s", exc
        )
    try:
        from datetime import datetime, timezone
        from memory.users import UserManager

        prof = UserManager.get_user_profile(internal_id) or {}
        bctx = prof.get("proactive_last_bandit_context")
        if isinstance(bctx, dict) and not bctx.get("credited") and bctx.get("sent_at"):
            sent_dt = datetime.fromisoformat(
                str(bctx["sent_at"]).replace("Z", "+00:00")
            )
            if sent_dt.tzinfo is None:
                sent_dt = sent_dt.replace(tzinfo=timezone.utc)
            delta_s = (datetime.now(timezone.utc) - sent_dt).total_seconds()
            if 0 <= delta_s <= 1800:
                from services.proactive_bandit import record_proactive_engagement

                record_proactive_engagement(
                    internal_id,
                    hour=int(bctx.get("hour", 0)),
                    category=str(bctx.get("category") or ""),
                    channel=str(bctx.get("channel") or source_channel),
                    engaged=True,
                )
                UserManager.update_user_profile(
                    internal_id,
                    {"proactive_last_bandit_context": {**bctx, "credited": True}},
                )
    except Exception as exc:
        logger.debug("Proactive bandit engagement credit skipped: %s", exc)
    try:
        from memory.narrative_extractor import extract_and_persist_narrative

        extract_and_persist_narrative(
            internal_id,
            clean_user_message,
            assistant_reply,
            source_channel=source_channel,
            source_message_id=source_message_id,
            history=history,
        )
    except Exception as exc:
        logger.debug("Narrative entity/thread extraction skipped: %s", exc)
    is_correction = bool(_CORRECTION_OR_UPDATE_CUE.search(clean_user_message))
    fact_source = "explicit_correction" if is_correction else "explicit_user_statement"

    life_updates, rejected_items = _extract_explicit_life_updates(clean_user_message)
    if rejected_items:
        _invalidate_replaced_memories(internal_id, rejected_items)
    if life_updates:
        try:
            from memory.adaptive import record_memories

            record_memories(
                internal_id,
                life_updates,
                evidence=clean_user_message,
                source="explicit_correction",
                source_message_id=source_message_id,
                source_channel=source_channel,
            )
        except Exception as exc:
            logger.debug("Explicit life update capture skipped: %s", exc)

    deterministic_facts = _extract_explicit_trip_facts(clean_user_message, history)
    if deterministic_facts:
        try:
            from memory.adaptive import record_memories
            from memory.users import UserManager

            existing = UserManager.get_user_profile(internal_id) or {}
            to_store = _filter_facts(existing, deterministic_facts)
            if to_store:
                record_memories(
                    internal_id,
                    to_store,
                    evidence=clean_user_message,
                    source=fact_source,
                    source_message_id=source_message_id,
                    source_channel=source_channel,
                )
        except Exception as exc:
            logger.debug("Deterministic trip memory capture skipped: %s", exc)

    # Async CPU-tier Structured Memory Compiler (role="fast", zero GPU contention).
    try:
        from memory.memory_compiler import (
            compile_and_apply_memory_delta,
            memory_compiler_enabled,
        )

        if memory_compiler_enabled():
            counts = compile_and_apply_memory_delta(
                internal_id,
                clean_user_message,
                assistant_reply,
                source_message_id=source_message_id,
                source_channel=source_channel,
            )
            if not counts.get("compiler_error"):
                return
    except Exception as exc:
        logger.debug("Structured memory compiler skipped: %s", exc)

    if not _should_attempt_extraction(clean_user_message):
        return

    try:
        new_facts = _extract_facts_via_llm(clean_user_message)
        if not new_facts:
            return

        from memory.users import UserManager  # noqa: PLC0415

        existing = UserManager.get_user_profile(internal_id) or {}
        to_store = _filter_facts(existing, new_facts)
        if to_store:
            try:
                from memory.adaptive import record_memories

                record_memories(
                    internal_id,
                    to_store,
                    evidence=clean_user_message,
                    source=fact_source,
                    source_message_id=source_message_id,
                    source_channel=source_channel,
                )
            except Exception as exc:
                logger.debug("Adaptive memory provenance skipped: %s", exc)
            logger.info(
                "Learning: stored %d fact(s) for user=%s — keys: %s",
                len(to_store),
                internal_id,
                list(to_store.keys()),
            )
    except Exception as exc:
        logger.debug("learn_from_exchange failed (non-critical): %s", exc)
