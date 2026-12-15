"""Event-driven, open-loop, cross-signal, and engagement-adaptive proactivity helpers.

Shifts proactive outreach away from arbitrary timers toward genuinely useful,
context-grounded moments:
1. Open-loop follow-ups from active ``memory_threads`` aged in the follow-up window.
2. Cross-signal awareness (e.g., severe weather + upcoming outdoor/travel event,
   or notable portfolio alert tied to an active investment thread).
3. Adaptive engagement timing learned from the local hours when the owner
   actually chats with Curie.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import logging
import os
import re
from typing import Any, Callable, Mapping, Sequence

logger = logging.getLogger(__name__)

_SEVERE_WEATHER_RE = re.compile(
    r"\b(?:typhoon|signal\s*(?:3|8|9|10)|amber|red|black\s*rainstorm|rainstorm|"
    r"thunderstorm|heavy\s*rain|storm\s*warning|flood|blizzard|heat\s*warning|cyclone)\b",
    re.I,
)
_OUTDOOR_OR_TRAVEL_RE = re.compile(
    r"\b(?:flight|airport|train|ferry|hike|hiking|run|running|walk|picnic|park|"
    r"beach|golf|tennis|commute|drive|outdoor|dinner|lunch|coffee|meeting|dentist|"
    r"doctor|trip|travel)\b",
    re.I,
)
_PORTFOLIO_THREAD_RE = re.compile(
    r"\b(?:schwab|portfolio|stock|stocks|invest|investing|equity|etf|market|earnings|rebalance)\b",
    re.I,
)


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _avoids_topic(text: str, user_profile: Mapping[str, Any]) -> bool:
    avoid = user_profile.get("proactive_avoid_topics") or ()
    low = str(text or "").casefold()
    return any(str(t).strip().casefold() in low for t in avoid if str(t).strip())


def open_loop_signature(thread_id: str, loop_text: str) -> str:
    """Return a stable dedupe signature for an (owner thread, open loop) pair."""
    norm = " ".join(str(loop_text or "").casefold().split())
    raw = f"{str(thread_id).strip()}:{norm}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def is_open_loop_on_cooldown(
    user_profile: Mapping[str, Any],
    thread_id: str,
    loop_text: str,
    *,
    now: datetime | None = None,
    cooldown_hours: float = 72.0,
) -> bool:
    """Return True if Curie already checked in on this open loop recently."""
    checked = user_profile.get("proactive_checked_loops")
    if not isinstance(checked, Mapping):
        return False
    sig = open_loop_signature(thread_id, loop_text)
    last = _parse_iso(checked.get(sig))
    if last is None:
        return False
    current = now or datetime.now(timezone.utc)
    return (current - last) < timedelta(hours=max(1.0, float(cooldown_hours)))


def mark_open_loop_checked_in(
    owner_id: str,
    thread_id: str,
    loop_text: str,
    *,
    now: datetime | None = None,
) -> dict[str, str]:
    """Persist a check-in timestamp so Curie won't nag twice about the same loop."""
    from memory import UserManager

    current = now or datetime.now(timezone.utc)
    profile = UserManager.get_user_profile(str(owner_id)) or {}
    checked = dict(profile.get("proactive_checked_loops") or {})
    sig = open_loop_signature(thread_id, loop_text)
    checked[sig] = current.isoformat()
    # Keep only the 40 most recent loop check-ins to bound profile size.
    if len(checked) > 40:
        ordered = sorted(checked.items(), key=lambda kv: str(kv[1]))[-40:]
        checked = dict(ordered)
    try:
        UserManager.update_user_profile(
            str(owner_id), {"proactive_checked_loops": checked}
        )
    except Exception as exc:
        logger.debug("Could not persist checked open loop: %s", exc)
    return checked


def has_outdoor_or_travel_event(calendar_events: Sequence[Mapping[str, Any]]) -> bool:
    """Return True if any upcoming calendar event involves outdoor/travel plans."""
    return any(
        _OUTDOOR_OR_TRAVEL_RE.search(
            f"{ev.get('title', '')} {ev.get('summary', '')} {ev.get('location', '')}"
        )
        for ev in calendar_events
    )


_OBLIGATION_PREFIX_RE = re.compile(
    r"^(?:(?:i\s+)?(?:still\s+)?(?:gotta|gonna|have\s+to|need\s+to|should|must|"
    r"want\s+to|wanna|planning\s+to|supposed\s+to)\s+)+",
    re.I,
)


def _humanize_loop_phrase(raw: str) -> str:
    """Turn a raw self-note like 'gotta book my flight to Kyoto' into natural check-in phrasing."""
    text = " ".join(str(raw or "").strip().split())
    text = _OBLIGATION_PREFIX_RE.sub("", text).strip(" ,.;:-")
    text = re.sub(r"\bmy\b", "your", text, flags=re.I)
    text = re.sub(r"\bmyself\b", "yourself", text, flags=re.I)
    return text or str(raw or "").strip()


def build_open_loop_candidates(
    owner_id: str,
    user_profile: Mapping[str, Any] | None = None,
    *,
    now: datetime | None = None,
    min_age_hours: float = 12.0,
    max_age_days: float = 14.0,
) -> list[dict[str, Any]]:
    """Build thoughtful, policy-compliant follow-up candidates from aged active open loops."""
    from memory.personal_graph import PersonalMemoryGraph

    profile = dict(user_profile or {})
    current = now or datetime.now(timezone.utc)
    min_delta = timedelta(hours=max(0.0, float(min_age_hours)))
    max_delta = timedelta(days=max(1.0, float(max_age_days)))
    cooldown_hours = float(profile.get("proactive_topic_cooldown_hours", 72))

    candidates: list[dict[str, Any]] = []
    threads = PersonalMemoryGraph().list_threads(
        str(owner_id), status="active", limit=10
    )
    for thread in threads:
        if not thread.open_loops:
            continue
        last_active = _parse_iso(thread.last_active_at)
        if last_active is None:
            continue
        age = current - last_active
        if age < min_delta or age > max_delta:
            continue
        loop = next(
            (
                item
                for item in thread.open_loops
                if not is_open_loop_on_cooldown(
                    profile,
                    thread.thread_id,
                    item,
                    now=current,
                    cooldown_hours=cooldown_hours,
                )
            ),
            None,
        )
        if not loop:
            continue
        combined = f"{thread.title} {loop}"
        if _avoids_topic(combined, profile):
            continue
        clean_loop = _humanize_loop_phrase(loop)
        clean_title = _humanize_loop_phrase(thread.title)
        starts_with_verb = bool(
            re.match(
                r"^(?:book|renew|email|call|message|text|finish|submit|pay|buy|"
                r"fix|send|schedule|cancel|check|review|update|prepare|pack|pick)\b",
                clean_loop,
                re.I,
            )
        )
        if starts_with_verb:
            prompt_text = f"Did you get a chance to {clean_loop}?"
        elif clean_title.casefold() not in clean_loop.casefold():
            prompt_text = (
                f"Quick check-in on {clean_title}: how did it go with {clean_loop}?"
            )
        else:
            prompt_text = f"Quick check-in: how did things go with {clean_loop}?"
        topic = f"open loop: {thread.title[:56]}"
        reason = (
            f"You have an active open loop in '{thread.title}' ('{loop[:80]}') "
            f"that hasn't been updated for {int(age.total_seconds() // 3600)}h."
        )
        candidates.append(
            {
                "kind": "open_loop",
                "category": "assist",
                "topic": topic,
                "reason": reason,
                "thread_id": thread.thread_id,
                "title": thread.title,
                "open_loop": loop,
                "message": prompt_text,
                "confidence": 0.92,
                "urgency": 0.72,
                "usefulness": 0.9,
                "priority": 0.86,
                "grounded": True,
                "source": "personal_memory_threads",
                "evidence": [
                    {
                        "source": "personal_memory_threads",
                        "reference": f"{thread.title}: {loop}"[:160],
                        "confidence": 0.92,
                        "observed_at": str(thread.last_active_at),
                    }
                ],
            }
        )
    return candidates[:3]


def build_cross_signal_candidates(
    owner_id: str,
    user_profile: Mapping[str, Any] | None = None,
    *,
    weather_summary: str | None = None,
    calendar_events: Sequence[Mapping[str, Any]] = (),
    portfolio_note: str | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Correlate weather, calendar, portfolio, and active threads for timely nudges."""
    from memory.personal_graph import PersonalMemoryGraph

    profile = dict(user_profile or {})
    observed = (now or datetime.now(timezone.utc)).isoformat()
    candidates: list[dict[str, Any]] = []

    if weather_summary and _SEVERE_WEATHER_RE.search(weather_summary):
        matching_event = next(
            (
                ev
                for ev in calendar_events
                if _OUTDOOR_OR_TRAVEL_RE.search(
                    f"{ev.get('title', '')} {ev.get('summary', '')} {ev.get('location', '')}"
                )
            ),
            None,
        )
        if matching_event is not None:
            title = str(
                matching_event.get("title")
                or matching_event.get("summary")
                or "your upcoming plan"
            ).strip()
            msg = (
                f"Heads up before {title}: weather looks rough "
                f"({weather_summary.strip()[:140]}). Worth allowing extra buffer or backup plans."
            )
            if not _avoids_topic(msg, profile):
                candidates.append(
                    {
                        "kind": "cross_signal_weather",
                        "category": "help",
                        "topic": f"weather alert: {title[:56]}",
                        "reason": (
                            f"Severe weather ('{weather_summary.strip()[:80]}') overlaps "
                            f"with your upcoming calendar event '{title[:60]}'."
                        ),
                        "title": title,
                        "message": msg,
                        "confidence": 0.95,
                        "urgency": 0.92,
                        "usefulness": 0.95,
                        "priority": 0.94,
                        "grounded": True,
                        "source": "weather+calendar",
                        "evidence": [
                            {
                                "source": "weather",
                                "reference": weather_summary.strip()[:160],
                                "confidence": 0.95,
                                "observed_at": observed,
                            },
                            {
                                "source": "calendar",
                                "reference": title[:160],
                                "confidence": 0.95,
                                "observed_at": observed,
                            },
                        ],
                    }
                )

    if portfolio_note and portfolio_note.strip():
        threads = PersonalMemoryGraph().list_threads(
            str(owner_id), status="active", limit=10
        )
        inv_thread = next(
            (
                t
                for t in threads
                if _PORTFOLIO_THREAD_RE.search(
                    f"{t.title} {t.summary} {' '.join(t.open_loops)}"
                )
            ),
            None,
        )
        if inv_thread is not None:
            msg = (
                f"Since you're tracking {inv_thread.title}: "
                f"{portfolio_note.strip()[:200]}"
            )
            if not _avoids_topic(msg, profile):
                candidates.append(
                    {
                        "kind": "cross_signal_portfolio",
                        "category": "assist",
                        "topic": f"portfolio alert: {inv_thread.title[:56]}",
                        "reason": (
                            f"Portfolio update relates directly to your active thread "
                            f"'{inv_thread.title[:60]}'."
                        ),
                        "thread_id": inv_thread.thread_id,
                        "title": inv_thread.title,
                        "message": msg,
                        "confidence": 0.9,
                        "urgency": 0.78,
                        "usefulness": 0.88,
                        "priority": 0.85,
                        "grounded": True,
                        "source": "portfolio+thread",
                        "evidence": [
                            {
                                "source": "portfolio",
                                "reference": portfolio_note.strip()[:160],
                                "confidence": 0.9,
                                "observed_at": observed,
                            },
                            {
                                "source": "personal_memory_threads",
                                "reference": inv_thread.title[:160],
                                "confidence": 0.9,
                                "observed_at": str(inv_thread.last_active_at),
                            },
                        ],
                    }
                )

    return candidates


def naturalize_proactive_candidate(
    candidate: Mapping[str, Any],
    user_profile: Mapping[str, Any] | None = None,
    *,
    llm_ask: Callable[..., str] | None = None,
) -> str:
    """Rewrite an open-loop or cross-signal template into warm, natural Dot-style prose.

    Runs on the CPU ``fast`` tier (zero GPU contention) only when explicitly
    enabled via ``CURIE_PROACTIVE_NATURALIZE_LLM=true`` or when *llm_ask* is
    injected in tests. Always falls back safely to the deterministic message.
    """
    fallback = str(candidate.get("message") or "").strip()
    kind = str(candidate.get("kind") or "").strip()
    if not fallback or kind not in {
        "open_loop",
        "cross_signal_weather",
        "cross_signal_portfolio",
    }:
        return fallback

    if llm_ask is None:
        if os.getenv("CURIE_PROACTIVE_NATURALIZE_LLM", "false").strip().lower() not in {
            "1",
            "true",
            "yes",
            "on",
        }:
            return fallback
        try:
            from llm import manager as llm_manager
            from llm.chat_prompt import ChatPrompt

            def _ask_fast(prompt_text: str) -> str:
                prompt = ChatPrompt(
                    prompt_text, [{"role": "user", "content": prompt_text}]
                )
                return llm_manager.ask_llm(
                    prompt,
                    temperature=0.45,
                    max_tokens=110,
                    role="fast",
                )

            llm_ask = _ask_fast
        except Exception:
            return fallback

    owner_name = str(
        (user_profile or {}).get("preferred_name")
        or (user_profile or {}).get("name")
        or ""
    ).strip()
    name_hint = f"Friend's name: {owner_name}\n" if owner_name else ""
    item_detail = _humanize_loop_phrase(str(candidate.get("open_loop") or fallback))
    topic_label = _humanize_loop_phrase(str(candidate.get("title") or ""))
    detail_line = (
        f"Topic: {topic_label} — {item_detail}"
        if topic_label and topic_label.casefold() not in item_detail.casefold()
        else f"Note: {item_detail}"
    )
    prompt_text = (
        "Write a single casual, warm check-in message from Curie (a relaxed, perceptive friend).\n"
        "Rules:\n"
        "- 1 short natural sentence in plain prose (no bullets, no labels, no colons like 'Quick check-in:').\n"
        "- Fix any raw shorthand or slang ('gotta', 'my') into natural second-person grammar.\n"
        "- NEVER use system jargon like 'open loop', 'thread', 'updated in X hours', or 'As an AI'.\n"
        "- Stick strictly to the supplied fact; never invent sensory claims ('I saw', 'I noticed', 'I felt').\n"
        '- Good example: "Hey Alex, did you get a chance to book your flight to Kyoto?"\n'
        f"{name_hint}"
        f"{detail_line}\n"
        f"Base draft: {fallback}\n"
        "Message only:\n"
    )
    try:
        raw = llm_ask(prompt_text)
        if not isinstance(raw, str):
            return fallback
        cleaned = " ".join(raw.strip().strip('"').strip("'").split())
        if (
            not cleaned
            or len(cleaned) < 12
            or len(cleaned) > 360
            or cleaned.startswith("[Error")
        ):
            return fallback
        if re.search(
            r"\b(?:open loop|memory thread|hasn't been updated|active thread)\b",
            cleaned,
            re.I,
        ):
            return fallback
        from services.proactive_policy import _UNSUPPORTED_PERSONAL_CLAIM

        if _UNSUPPORTED_PERSONAL_CLAIM.search(cleaned):
            return fallback
        return cleaned
    except Exception as exc:
        logger.debug("Proactive naturalization skipped: %s", exc)
        return fallback


def record_engagement_hour(owner_id: str, local_hour: int) -> dict[str, int]:
    """Increment the owner's 24-bucket responsive-hour histogram."""
    from memory import UserManager

    hour_key = str(int(local_hour) % 24)
    profile = UserManager.get_user_profile(str(owner_id)) or {}
    hist = dict(profile.get("engagement_hours_hist") or {})
    clean: dict[str, int] = {}
    for k, v in hist.items():
        try:
            clean[str(int(k) % 24)] = max(0, int(v))
        except (TypeError, ValueError):
            continue
    clean[hour_key] = clean.get(hour_key, 0) + 1
    try:
        UserManager.update_user_profile(str(owner_id), {"engagement_hours_hist": clean})
    except Exception as exc:
        logger.debug("Could not persist engagement hour histogram: %s", exc)
    return clean


def engagement_weight_for_hour(
    user_profile: Mapping[str, Any] | None, local_hour: int
) -> float:
    """Return a [0.2, 1.0] engagement score for *local_hour* based on owner history.

    Returns 1.0 when insufficient history exists (<5 samples) so new owners are
    never suppressed before patterns emerge.
    """
    hist = (user_profile or {}).get("engagement_hours_hist")
    if not isinstance(hist, Mapping):
        return 1.0
    counts: dict[int, int] = {}
    for k, v in hist.items():
        try:
            counts[int(k) % 24] = max(0, int(v))
        except (TypeError, ValueError):
            continue
    total = sum(counts.values())
    if total < 5:
        return 1.0
    target = int(local_hour) % 24
    # Smooth with adjacent +/-1 hour neighbors so natural routines aren't brittle.
    neighborhood = (
        counts.get(target, 0)
        + 0.5 * counts.get((target - 1) % 24, 0)
        + 0.5 * counts.get((target + 1) % 24, 0)
    )
    peak = max(
        (
            counts.get(h, 0)
            + 0.5 * counts.get((h - 1) % 24, 0)
            + 0.5 * counts.get((h + 1) % 24, 0)
            for h in range(24)
        ),
        default=1.0,
    )
    if peak <= 0:
        return 1.0
    return round(0.2 + 0.8 * (neighborhood / peak), 3)


def best_engagement_hours(
    user_profile: Mapping[str, Any] | None, *, top_n: int = 3
) -> list[int]:
    """Return the top N local hours when the owner most often chats."""
    hist = (user_profile or {}).get("engagement_hours_hist")
    if not isinstance(hist, Mapping):
        return []
    pairs: list[tuple[int, int]] = []
    for k, v in hist.items():
        try:
            pairs.append((int(k) % 24, max(0, int(v))))
        except (TypeError, ValueError):
            continue
    pairs.sort(key=lambda item: item[1], reverse=True)
    return [hour for hour, count in pairs[: max(1, int(top_n))] if count > 0]


__all__ = [
    "best_engagement_hours",
    "build_cross_signal_candidates",
    "build_open_loop_candidates",
    "engagement_weight_for_hour",
    "has_outdoor_or_travel_event",
    "is_open_loop_on_cooldown",
    "mark_open_loop_checked_in",
    "naturalize_proactive_candidate",
    "open_loop_signature",
    "record_engagement_hour",
]
