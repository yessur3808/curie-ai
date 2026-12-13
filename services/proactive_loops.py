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
import logging
import re
from typing import Any, Mapping, Sequence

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


def build_open_loop_candidates(
    owner_id: str,
    user_profile: Mapping[str, Any] | None = None,
    *,
    now: datetime | None = None,
    min_age_hours: float = 12.0,
    max_age_days: float = 14.0,
) -> list[dict[str, Any]]:
    """Build thoughtful follow-up candidates from aged active open loops."""
    from memory.personal_graph import PersonalMemoryGraph

    profile = dict(user_profile or {})
    current = now or datetime.now(timezone.utc)
    min_delta = timedelta(hours=max(0.0, float(min_age_hours)))
    max_delta = timedelta(days=max(1.0, float(max_age_days)))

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
        loop = thread.open_loops[0]
        combined = f"{thread.title} {loop}"
        if _avoids_topic(combined, profile):
            continue
        prompt_text = (
            f"Quick check-in on {thread.title}: how did it go with {loop}?"
            if thread.title.casefold() not in loop.casefold()
            else f"Quick check-in: how did things go with {loop}?"
        )
        candidates.append(
            {
                "kind": "open_loop",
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
) -> list[dict[str, Any]]:
    """Correlate weather, calendar, portfolio, and active threads for timely nudges."""
    from memory.personal_graph import PersonalMemoryGraph

    profile = dict(user_profile or {})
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
                        "message": msg,
                        "confidence": 0.95,
                        "urgency": 0.92,
                        "usefulness": 0.95,
                        "priority": 0.94,
                        "grounded": True,
                        "source": "weather+calendar",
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
                        "thread_id": inv_thread.thread_id,
                        "message": msg,
                        "confidence": 0.9,
                        "urgency": 0.78,
                        "usefulness": 0.88,
                        "priority": 0.85,
                        "grounded": True,
                        "source": "portfolio+thread",
                    }
                )

    return candidates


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
    "record_engagement_hour",
]
