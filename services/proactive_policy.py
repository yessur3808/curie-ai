"""Persistent, user-controlled policy for unsolicited proactive messages."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from memory import UserManager

_COMMAND = re.compile(r"^/?proactive(?:\s+(?P<action>.*))?$", re.I)
_WHY = re.compile(r"\bwhy did you (?:send|message|suggest) (?:this|that)\b", re.I)
_DURATIONS = {"1h": 1, "8h": 8, "1d": 24, "1w": 168}
_KIND_WEIGHT = {
    "deadline": 1.0,
    "reminder": 0.95,
    "cross_signal_weather": 0.92,
    "travel_disruption": 0.9,
    "open_loop": 0.86,
    "cross_signal_portfolio": 0.84,
    "commitment": 0.82,
    "device_health": 0.75,
    "tracked_goal": 0.7,
    "practical_help": 0.78,
    "assistance": 0.72,
    "life_easier": 0.65,
    "entertainment": 0.3,
    "routine": 0.55,
    "check_in": 0.2,
}
_PROACTIVE_CATEGORIES = ("help", "assist", "ease", "fun", "companion")
_DEFAULT_CATEGORY_BY_KIND = {
    "deadline": "help",
    "reminder": "help",
    "cross_signal_weather": "help",
    "travel_disruption": "help",
    "open_loop": "assist",
    "cross_signal_portfolio": "assist",
    "commitment": "help",
    "device_health": "help",
    "tracked_goal": "help",
    "practical_help": "help",
    "assistance": "assist",
    "life_easier": "ease",
    "entertainment": "fun",
    "routine": "assist",
    "check_in": "companion",
}
_DEVICE_COMMAND_THEME = re.compile(
    r"\b(?:turn|switch|power)\s+(?:on|off)\b|\b(?:all|both)\s+(?:lights?|devices?)\b",
    re.I,
)
_UNSUPPORTED_PERSONAL_CLAIM = re.compile(
    r"\bi\s+(?:saw|noticed|heard|watched|felt|remembered)\b|"
    r"\b(?:the sky|your mood|your expression)\s+(?:looks?|seems?)\b",
    re.I,
)


@dataclass(frozen=True, slots=True)
class ProactiveEvidence:
    source: str
    reference: str
    confidence: float
    observed_at: str = ""

    @classmethod
    def from_value(cls, value: Mapping[str, Any]) -> "ProactiveEvidence":
        return cls(
            source=str(value.get("source") or "unknown")[:64],
            reference=str(value.get("reference") or "")[:160],
            confidence=max(0.0, min(float(value.get("confidence", 0)), 1.0)),
            observed_at=str(value.get("observed_at") or "")[:64],
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "reference": self.reference,
            "confidence": self.confidence,
            "observed_at": self.observed_at,
        }


@dataclass(frozen=True, slots=True)
class ProactiveCandidate:
    kind: str
    category: str
    topic: str
    reason: str
    confidence: float
    urgency: float = 0.0
    usefulness: float = 0.0
    priority: float = 0.5
    message: str = ""
    evidence: tuple[ProactiveEvidence, ...] = ()

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "ProactiveCandidate":
        evidence = tuple(
            ProactiveEvidence.from_value(item)
            for item in value.get("evidence", ())
            if isinstance(item, Mapping)
        )
        kind = str(value.get("kind") or "routine")[:40]
        return cls(
            kind=kind,
            category=str(
                value.get("category") or _DEFAULT_CATEGORY_BY_KIND.get(kind, "assist")
            )[:20],
            topic=str(value.get("topic") or "general")[:80],
            reason=str(value.get("reason") or "")[:180],
            confidence=max(0.0, min(float(value.get("confidence", 0)), 1.0)),
            urgency=max(0.0, min(float(value.get("urgency", 0)), 1.0)),
            usefulness=max(0.0, min(float(value.get("usefulness", 0)), 1.0)),
            priority=max(0.0, min(float(value.get("priority", 0.5)), 1.0)),
            message=str(value.get("message") or "")[:1000],
            evidence=evidence,
        )

    def rejection_reason(self) -> str | None:
        if not self.reason:
            return "missing_reason"
        if _DEVICE_COMMAND_THEME.search(f"{self.topic} {self.message}"):
            return "device_command_is_not_a_theme"
        if _UNSUPPORTED_PERSONAL_CLAIM.search(self.message) and not self.evidence:
            return "unsupported_personal_claim"
        if self.evidence and max(item.confidence for item in self.evidence) < 0.65:
            return "weak_evidence"
        return None

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "category": self.category,
            "topic": self.topic,
            "reason": self.reason,
            "confidence": self.confidence,
            "urgency": self.urgency,
            "usefulness": self.usefulness,
            "priority": self.priority,
            "message": self.message,
            "evidence": [item.as_dict() for item in self.evidence],
        }


def rank_candidates(candidates: list[dict], profile: dict) -> list[dict]:
    """Rank grounded opportunities and attach a traceable score explanation."""
    excluded = {
        str(value).casefold() for value in profile.get("proactive_avoid_topics", [])
    }
    categories = set(settings(profile)["categories"])
    ranked = []
    for raw_candidate in candidates:
        candidate = ProactiveCandidate.from_mapping(raw_candidate)
        if candidate.category not in categories:
            continue
        topic = candidate.topic.casefold()
        if any(item and item in topic for item in excluded):
            continue
        if candidate.rejection_reason() is not None:
            continue
        confidence = candidate.confidence
        if confidence < 0.65:
            continue
        urgency = candidate.urgency
        usefulness = candidate.usefulness
        priority = candidate.priority
        kind = candidate.kind
        score = (
            0.28 * urgency
            + 0.28 * usefulness
            + 0.24 * confidence
            + 0.12 * priority
            + 0.08 * _KIND_WEIGHT.get(kind, 0.4)
        )
        extra_meta = {
            key: raw_candidate[key]
            for key in ("thread_id", "open_loop", "finding_id")
            if raw_candidate.get(key)
        }
        ranked.append(
            {
                **candidate.as_dict(),
                **extra_meta,
                "score": round(score, 4),
                "ranking_reason": f"kind={kind}; urgency={urgency:.2f}; usefulness={usefulness:.2f}; confidence={confidence:.2f}; priority={priority:.2f}",
            }
        )
    return sorted(ranked, key=lambda item: item["score"], reverse=True)


def _parse_time(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def settings(profile: dict) -> dict:
    """Return the bounded, user-visible proactive settings."""
    quiet = profile.get("proactive_quiet_hours") or {"start": 22, "end": 8}
    raw_categories = profile.get("proactive_categories")
    categories = [
        str(value).casefold()
        for value in (
            raw_categories
            if isinstance(raw_categories, (list, tuple, set))
            else _PROACTIVE_CATEGORIES
        )
        if str(value).casefold() in _PROACTIVE_CATEGORIES
    ]
    return {
        "enabled": profile.get("proactive_messaging_enabled") is True,
        "timezone": profile.get("timezone") or "UTC",
        "quiet_hours": {
            "start": int(quiet.get("start", 22)) % 24,
            "end": int(quiet.get("end", 8)) % 24,
        },
        "daily_max": max(0, min(int(profile.get("proactive_daily_max", 1)), 10)),
        "weekly_max": max(0, min(int(profile.get("proactive_weekly_max", 7)), 50)),
        "topic_cooldown_hours": max(
            1, min(int(profile.get("proactive_topic_cooldown_hours", 72)), 720)
        ),
        "interval_hours": max(
            1.0, min(float(profile.get("proactive_interval_hours", 24)), 168.0)
        ),
        "style": str(profile.get("proactive_style", "balanced")),
        "opportunity_only": profile.get("proactive_opportunity_only") is True,
        "concierge_enabled": profile.get("proactive_concierge_enabled") is True,
        "categories": list(dict.fromkeys(categories)),
        "snoozed_until": profile.get("proactive_snoozed_until"),
        "excluded_topics": list(profile.get("proactive_avoid_topics", []))[:20],
        "delivery_channels": list(profile.get("proactive_delivery_channels", []))[:10],
    }


def delivery_allowed(
    profile: dict, topic: str, now: datetime | None = None
) -> tuple[bool, str]:
    """Evaluate every delivery bound without mutating the profile."""
    now = now or datetime.now(timezone.utc)
    cfg = settings(profile)
    if not cfg["enabled"]:
        return False, "not_opted_in"
    if any(
        str(item).casefold() in str(topic).casefold()
        for item in cfg["excluded_topics"]
        if str(item).strip()
    ):
        return False, "excluded_topic"
    snooze = _parse_time(cfg["snoozed_until"])
    if snooze and now < snooze:
        return False, "snoozed"
    try:
        local_now = now.astimezone(ZoneInfo(cfg["timezone"]))
    except (ZoneInfoNotFoundError, TypeError, ValueError):
        return False, "invalid_timezone"
    start, end = cfg["quiet_hours"].values()
    quiet = start != end and (
        start <= local_now.hour < end
        if start < end
        else local_now.hour >= start or local_now.hour < end
    )
    if quiet:
        return False, "quiet_hours"
    sent = [
        dt
        for value in profile.get("proactive_sent_at", [])
        if (dt := _parse_time(value))
    ]
    if sum(dt >= now - timedelta(days=1) for dt in sent) >= cfg["daily_max"]:
        return False, "daily_limit"
    if sum(dt >= now - timedelta(days=7) for dt in sent) >= cfg["weekly_max"]:
        return False, "weekly_limit"
    last_topic = _parse_time(
        (profile.get("proactive_topic_last_sent") or {}).get(topic)
    )
    rejection_count = max(0, int(profile.get("proactive_rejection_count", 0)))
    # Silence is ambiguous and must not be treated as rejection. Only explicit
    # negative feedback lengthens a topic cooldown.
    multiplier = min(4, 1 + rejection_count)
    if last_topic and now - last_topic < timedelta(
        hours=cfg["topic_cooldown_hours"] * multiplier
    ):
        return False, "topic_cooldown"
    return True, "allowed"


def delivery_updates(
    profile: dict, topic: str, reason: str, now: datetime | None = None
) -> dict:
    """Build bounded persistence fields after a confirmed successful delivery."""
    now = now or datetime.now(timezone.utc)
    sent = [
        dt.isoformat()
        for value in profile.get("proactive_sent_at", [])
        if (dt := _parse_time(value)) and dt >= now - timedelta(days=7)
    ]
    topics = dict(profile.get("proactive_topic_last_sent") or {})
    topics[str(topic)[:80]] = now.isoformat()
    return {
        "proactive_sent_at": [*sent, now.isoformat()][-50:],
        "proactive_topic_last_sent": dict(list(topics.items())[-50:]),
        "proactive_last_topic": str(topic)[:80],
        "proactive_last_reason": str(reason)[:180],
        "proactive_awaiting_response": True,
    }


def mark_user_response(internal_id: str, profile: dict) -> None:
    if profile.get("proactive_awaiting_response"):
        UserManager.update_user_profile(
            internal_id, {"proactive_awaiting_response": False}
        )


def handle_proactive_command(internal_id: str, text: str) -> str | None:
    """Handle opt-in, settings, snooze, disable, and privacy-safe why controls."""
    match = _COMMAND.match(text.strip())
    profile = UserManager.get_user_profile(internal_id) or {}
    if not match:
        if _WHY.search(text):
            reason = (
                profile.get("proactive_last_reason")
                or "No proactive message reason is available."
            )
            return (
                f"Why: {reason} You can use /proactive snooze 1d or /proactive disable."
            )
        return None
    action = (match.group("action") or "settings").strip().casefold()
    if action in {"enable", "on"}:
        UserManager.update_user_profile(
            internal_id, {"proactive_messaging_enabled": True}
        )
        return "Proactive messages are enabled. Use /proactive to review the delivery limits."
    if action in {"disable", "off"}:
        UserManager.update_user_profile(
            internal_id, {"proactive_messaging_enabled": False}
        )
        return "Proactive messages are disabled."
    if action.startswith("snooze "):
        duration = action.split(maxsplit=1)[1]
        if duration not in _DURATIONS:
            return "Choose a snooze duration: 1h, 8h, 1d, or 1w."
        until = datetime.now(timezone.utc) + timedelta(hours=_DURATIONS[duration])
        UserManager.update_user_profile(
            internal_id, {"proactive_snoozed_until": until.isoformat()}
        )
        return f"Proactive messages are snoozed until {until.isoformat()}."
    if action.startswith("exclude "):
        topic = action.split(maxsplit=1)[1].strip()[:80]
        topics = list(
            dict.fromkeys([*profile.get("proactive_avoid_topics", []), topic])
        )[-20:]
        UserManager.update_user_profile(internal_id, {"proactive_avoid_topics": topics})
        return f"I won’t send proactive messages about `{topic}`."
    if action.startswith("allow-topic "):
        topic = action.split(maxsplit=1)[1].strip().casefold()
        topics = [
            item
            for item in profile.get("proactive_avoid_topics", [])
            if str(item).casefold() != topic
        ]
        UserManager.update_user_profile(internal_id, {"proactive_avoid_topics": topics})
        return f"Proactive messages about `{topic}` are allowed again."
    if action.startswith("channel "):
        channel = action.split(maxsplit=1)[1].strip().casefold()
        if channel not in {"telegram", "discord", "whatsapp", "slack", "signal", "api"}:
            return "Choose telegram, discord, whatsapp, slack, signal, or api."
        UserManager.update_user_profile(
            internal_id, {"proactive_delivery_channels": [channel]}
        )
        return f"Proactive messages will prefer {channel}."
    if action.startswith("quiet "):
        window_match = re.search(
            r"(\d{1,2})(?::\d{2})?\s*(am|pm)?\s*(?:to|-|–|—|until)\s*(\d{1,2})(?::\d{2})?\s*(am|pm)?",
            action,
            re.I,
        )
        if not window_match:
            return "Use `/proactive quiet 22-8` or `/proactive quiet 11pm to 7am`."
        start_h = _parse_hour_token(window_match.group(1), window_match.group(2))
        end_h = _parse_hour_token(window_match.group(3), window_match.group(4))
        if start_h is None or end_h is None:
            return "Quiet hours must be valid hours between 0 and 23."
        UserManager.update_user_profile(
            internal_id,
            {"proactive_quiet_hours": {"start": start_h, "end": end_h}},
        )
        return f"Quiet hours updated to {start_h:02d}:00–{end_h:02d}:00."
    if action.startswith("categories"):
        raw = action.removeprefix("categories").strip()
        if not raw:
            configured = settings(profile)["categories"]
            return "Proactive categories: " + ", ".join(configured or ["none"])
        requested = list(
            dict.fromkeys(part for part in re.split(r"[\s,]+", raw) if part)
        )
        invalid = [item for item in requested if item not in _PROACTIVE_CATEGORIES]
        if invalid or not requested:
            return "Choose one or more: help, assist, ease, fun, companion."
        UserManager.update_user_profile(
            internal_id,
            {
                "proactive_categories": requested,
                "proactive_concierge_enabled": True,
                "proactive_messaging_enabled": True,
            },
        )
        return "Proactive categories are now: " + ", ".join(requested) + "."
    if action in {"concierge on", "concierge enable"}:
        UserManager.update_user_profile(
            internal_id,
            {
                "proactive_concierge_enabled": True,
                "proactive_messaging_enabled": True,
            },
        )
        return "Proactive concierge is enabled."
    if action in {"concierge off", "concierge disable"}:
        UserManager.update_user_profile(
            internal_id, {"proactive_concierge_enabled": False}
        )
        return "Proactive concierge is disabled."
    if action.startswith("mode "):
        mode = action.split(maxsplit=1)[1].strip().casefold()
        presets = {
            "quiet": {
                "proactive_style": "quiet",
                "proactive_interval_hours": 24,
                "proactive_daily_max": 1,
                "proactive_weekly_max": 7,
                "proactive_topic_cooldown_hours": 72,
                "proactive_generation_cooldown_hours": 6,
            },
            "balanced": {
                "proactive_style": "balanced",
                "proactive_interval_hours": 8,
                "proactive_daily_max": 2,
                "proactive_weekly_max": 12,
                "proactive_topic_cooldown_hours": 36,
                "proactive_generation_cooldown_hours": 4,
            },
            "companion": {
                "proactive_style": "companion",
                "proactive_interval_hours": 3,
                "proactive_daily_max": 4,
                "proactive_weekly_max": 24,
                "proactive_topic_cooldown_hours": 12,
                "proactive_generation_cooldown_hours": 2,
            },
        }
        if mode not in presets:
            return "Choose proactive mode: quiet, balanced, or companion."
        UserManager.update_user_profile(
            internal_id,
            {
                **presets[mode],
                "proactive_messaging_enabled": True,
                "proactive_ignored_count": 0,
                "proactive_awaiting_response": False,
            },
        )
        return (
            f"Proactive mode is now {mode}: up to {presets[mode]['proactive_daily_max']} "
            f"messages per day, normally at least {presets[mode]['proactive_interval_hours']} "
            "hours apart, with quiet hours still respected."
        )
    if action in {"why", "why did you send this?", "settings", "status"}:
        if action.startswith("why"):
            reason = (
                profile.get("proactive_last_reason")
                or "No proactive message reason is available."
            )
            return f"Why: {reason}"
        cfg = settings(profile)
        quiet = cfg["quiet_hours"]
        cadence = (
            "only when there is something relevant to share; no timed check-ins"
            if cfg["opportunity_only"]
            else f"cadence {cfg['interval_hours']:g}h"
        )
        return (
            f"Proactive: {'enabled' if cfg['enabled'] else 'disabled'}; timezone {cfg['timezone']}; "
            f"mode {cfg['style']}; quiet hours {quiet['start']:02d}:00–{quiet['end']:02d}:00; "
            f"{cadence}; limits {cfg['daily_max']}/day, "
            f"{cfg['weekly_max']}/week; topic cooldown {cfg['topic_cooldown_hours']}h; "
            f"concierge {'enabled' if cfg['concierge_enabled'] else 'disabled'}; categories "
            f"{', '.join(cfg['categories']) or 'none'}; "
            f"snoozed until {cfg['snoozed_until'] or 'not snoozed'}. Excluded topics: "
            f"{', '.join(cfg['excluded_topics']) or 'none'}; channels: "
            f"{', '.join(cfg['delivery_channels']) or 'identity-linked default'}."
        )
    return "Use /proactive, enable, disable, mode quiet|balanced|companion, quiet 22-8, concierge on|off, categories help assist ease fun companion, snooze 1d, exclude <topic>, channel <name>, or why."


def _parse_hour_token(raw_hour: str, meridiem: str | None) -> int | None:
    try:
        hour = int(raw_hour)
    except ValueError:
        return None
    if meridiem:
        mer = meridiem.strip().casefold()
        if hour < 1 or hour > 12:
            return None
        if mer == "pm" and hour != 12:
            hour += 12
        elif mer == "am" and hour == 12:
            hour = 0
        return hour
    return hour if 0 <= hour <= 23 else None


# ── Targeted Natural-Language Brief / Discovery Controls ──────────────────

_BRIEF_STOP_INTENT_RE = re.compile(
    r"\b(?:stop|pause|disable|turn\s+off|mute|cancel|unsubscribe\s+from|"
    r"no\s+more|don['’]t\s+(?:send|want|need)|do\s+not\s+(?:send|want|need)|"
    r"quit\s+sending|enough\s+(?:with|of))\b",
    re.I,
)
_BRIEF_RESUME_INTENT_RE = re.compile(
    r"\b(?:resume|re-?enable|turn\s+(?:back\s+)?on|enable|start\s+sending(?:\s+again)?|"
    r"bring\s+back|unpause)\b",
    re.I,
)
_DEMONSTRATIVE_RE = re.compile(r"\b(?:these|those|this|them)\b", re.I)

# Ordered stream specs: (stream_id, profile_flag, human_label, explicit_text_re, message_signature_re)
_BRIEF_STREAMS: tuple[tuple[str, str, str, re.Pattern[str], re.Pattern[str]], ...] = (
    (
        "ai_scout",
        "ai_scout_enabled",
        "Curie's discoveries (AI & tech picks)",
        re.compile(
            r"\b(?:discover(?:y|ies)|tech\s+picks?|tech\s+espresso|ai\s+scout|"
            r"ai\s+updates?|ai\s+discover(?:y|ies)|curie['’]?s\s+discover(?:y|ies))\b",
            re.I,
        ),
        re.compile(
            r"curie['’]?s\s+(?:discoveries|tech\s+picks)|tech\s+espresso|"
            r"source\s+announcement|unverified\s+x\s+lead|not\s+independently\s+tested",
            re.I,
        ),
    ),
    (
        "morning_weather",
        "morning_weather_enabled",
        "morning weather briefs",
        re.compile(
            r"\b(?:morning\s+weather(?:\s+(?:briefs?|updates?|alerts?|reports?))?|"
            r"weather\s+(?:briefs?|updates?|alerts?|reports?|notifications?|messages?)|"
            r"daily\s+weather|morning\s+forecast(?:\s+briefs?)?|"
            r"forecast\s+(?:briefs?|updates?|alerts?))\b",
            re.I,
        ),
        re.compile(
            r"bonjour,\s*hong\s+kong|jacket\s+verdict|umbrella\s+verdict|"
            r"light\s+jacket\s+weather|the\s+sky\s+has\s+submitted\s+its\s+plans|"
            r"open-meteo\s+forecast|hong\s+kong\s+observatory",
            re.I,
        ),
    ),
    (
        "portfolio_briefs",
        "portfolio_briefs_enabled",
        "portfolio analytics briefs",
        re.compile(
            r"\b(?:portfolio\s+(?:briefs?|updates?|analytics?(?:\s+briefs?)?)|"
            r"website\s+analytics?(?:\s+(?:briefs?|updates?))?|"
            r"observatory\s+(?:briefs?|updates?)|ga4\s+(?:briefs?|updates?))\b",
            re.I,
        ),
        re.compile(
            r"\b(?:portfolio\s+analytics|curie\s+observatory|ga4|page\s+views?|"
            r"from\s+your\s+observatory|analytics\s+signals)\b",
            re.I,
        ),
    ),
    (
        "self_enhancement",
        "self_enhancement_enabled",
        "self-enhancement reports",
        re.compile(
            r"\b(?:self[- ]?enhancement(?:\s+(?:reports?|alerts?|updates?|scans?))?|"
            r"findings\s+tracked)\b",
            re.I,
        ),
        re.compile(
            r"curie\s+self-enhancement|use\s+/enhance\s+list",
            re.I,
        ),
    ),
    (
        "autonomous_news",
        "autonomous_news_enabled",
        "autonomous news updates",
        re.compile(
            r"\b(?:news\s+(?:briefs?|updates?|digest|alerts?)|daily\s+news|"
            r"autonomous\s+news|(?:sending|send)\s+(?:me\s+)?news\b)\b",
            re.I,
        ),
        re.compile(
            r"multiple\s+independent\s+outlets|autonomous\s+news|regional\s+news|"
            r"signal\s+from\s+the\s+noise|independent\s+sources;\s+not\s+independently\s+verified",
            re.I,
        ),
    ),
    (
        "autonomous_learning",
        "autonomous_learning_enabled",
        "autonomous learning updates",
        re.compile(
            r"\b(?:autonomous\s+learning(?:\s+(?:updates?|scans?|research))?|"
            r"background\s+research\s+updates?)\b",
            re.I,
        ),
        re.compile(r"autonomous\s+learning", re.I),
    ),
    (
        "bounded_autonomy",
        "bounded_autonomy_enabled",
        "bounded autonomy maintenance",
        re.compile(
            r"\b(?:bounded\s+autonomy(?:\s+(?:scans?|reports?|maintenance))?|"
            r"repo(?:sitory)?\s+maintenance\s+scans?)\b",
            re.I,
        ),
        re.compile(r"curie\s+maintenance|use\s+/autonomy", re.I),
    ),
    (
        "open_source",
        "open_source_contributions_enabled",
        "open-source contribution scans",
        re.compile(
            r"\b(?:open[- ]?source\s+(?:scans?|contributions?|proposals?|updates?))\b",
            re.I,
        ),
        re.compile(r"open[- ]?source\s+contribution|/opensource\s+review", re.I),
    ),
    (
        "x_research",
        "x_research_enabled",
        "X research updates",
        re.compile(r"\b(?:x\s+research(?:\s+(?:updates?|scans?))?)\b", re.I),
        re.compile(r"x\s+research\s+digest|/xresearch", re.I),
    ),
)

_STREAM_PENDING_CLEAR: dict[str, str] = {
    "self_enhancement": "self_enhancement_pending_report_id",
    "bounded_autonomy": "bounded_autonomy_pending_report_id",
    "open_source": "open_source_pending_preview_id",
}

_KEEP_EXCLUSION_RE = re.compile(
    r"\b(?:keep|not|except|still\s+want|leave)\s+(?:the\s+|my\s+)?"
    r"(?P<kept>morning\s+weather|weather|discover(?:y|ies)|tech\s+picks?|portfolio|news|self[- ]?enhancement)\b",
    re.I,
)

_NL_QUIET_HOURS_RE = re.compile(
    r"\b(?:(?:set|change|update|make)\s+(?:my\s+)?quiet\s+hours|"
    r"quiet\s+hours\s+(?:to|from)|"
    r"don['’]t\s+(?:message|ping|text|disturb)\s+me\s+(?:between|from))\b"
    r".*?(\d{1,2})(?::\d{2})?\s*(am|pm)?\s*(?:to|and|-|–|—|until)\s*(\d{1,2})(?::\d{2})?\s*(am|pm)?",
    re.I,
)

_NL_WEATHER_TIME_RE = re.compile(
    r"\b(?:send|deliver|move|set|change)\s+(?:my\s+)?morning\s+weather(?:\s+(?:brief|update|report))?\s+"
    r"(?:to|at)\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b",
    re.I,
)

_NL_GLOBAL_PROACTIVE_RE = re.compile(
    r"\b(?:proactive\s+(?:messages?|check[- ]?ins?|updates?|outreach|pings?))\b",
    re.I,
)


def _classify_stream_from_message(message_text: str) -> str | None:
    sample = str(message_text or "").strip()
    if not sample:
        return None
    for stream_id, _, _, _, sig_re in _BRIEF_STREAMS:
        if sig_re.search(sample):
            return stream_id
    return None


def _explicit_streams_in_text(text: str) -> list[str]:
    kept_streams: set[str] = set()
    for m in _KEEP_EXCLUSION_RE.finditer(text):
        kept_frag = m.group("kept").strip().casefold()
        if "weather" in kept_frag:
            kept_streams.add("morning_weather")
            continue
        for stream_id, _, _, exp_re, _ in _BRIEF_STREAMS:
            if exp_re.search(kept_frag):
                kept_streams.add(stream_id)
    cleaned = _KEEP_EXCLUSION_RE.sub(" ", text)
    matched: list[str] = []
    for stream_id, _, _, exp_re, _ in _BRIEF_STREAMS:
        if stream_id not in kept_streams and exp_re.search(cleaned):
            matched.append(stream_id)
    return matched


def handle_targeted_brief_control(
    internal_id: str,
    text: str,
    *,
    reply_to_text: str = "",
    reply_to_from_bot: bool | None = None,
    recent_assistant_messages: tuple[str, ...] | list[str] = (),
) -> str | None:
    """Accurately stop or resume ONLY the specific brief/discovery stream requested.

    Also handles deterministic natural-language schedule & global proactive controls
    (quiet hours, morning weather time, global proactive pause/disable/enable) so
    they never fall through to LLM hallucination or home-automation hijacking.
    """
    raw = str(text or "").strip()
    if not raw or raw.startswith("/") or len(raw.split()) > 28:
        return None

    # 1. Natural-language quiet hours update
    qh_match = _NL_QUIET_HOURS_RE.search(raw)
    if qh_match:
        start_h = _parse_hour_token(qh_match.group(1), qh_match.group(2))
        end_h = _parse_hour_token(qh_match.group(3), qh_match.group(4))
        if start_h is not None and end_h is not None:
            UserManager.update_user_profile(
                internal_id,
                {"proactive_quiet_hours": {"start": start_h, "end": end_h}},
            )
            return f"Quiet hours updated to {start_h:02d}:00–{end_h:02d}:00."

    # 2. Natural-language morning weather schedule time update
    wt_match = _NL_WEATHER_TIME_RE.search(raw)
    if wt_match:
        hour = _parse_hour_token(wt_match.group(1), wt_match.group(3))
        minute = int(wt_match.group(2) or "0")
        if hour is not None and 0 <= minute <= 59:
            formatted = f"{hour:02d}:{minute:02d}"
            UserManager.update_user_profile(
                internal_id,
                {
                    "morning_weather_time": formatted,
                    "morning_weather_enabled": True,
                },
            )
            return f"Morning weather brief time set to {formatted}."

    is_stop = bool(_BRIEF_STOP_INTENT_RE.search(raw))
    is_resume = bool(_BRIEF_RESUME_INTENT_RE.search(raw)) and not is_stop
    if not (is_stop or is_resume):
        return None

    # Ignore unrelated operational/chat commands ("stop the music", "turn off the lamp")
    if re.search(
        r"\b(?:light|lamp|plug|tv|music|fan|ac|heater|alarm|timer|reminder|task|bot)\b",
        raw,
        re.I,
    ):
        return None

    # 3. Natural-language global proactive messages pause/disable/enable
    if _NL_GLOBAL_PROACTIVE_RE.search(raw) and not _explicit_streams_in_text(raw):
        if is_stop:
            snooze_match = re.search(
                r"\bfor\s+(\d+)\s*(hour|hr|h|day|d)s?\b", raw, re.I
            )
            if snooze_match:
                qty = max(1, int(snooze_match.group(1)))
                unit = snooze_match.group(2).casefold()
                delta = (
                    timedelta(days=min(30, qty))
                    if unit.startswith("d")
                    else timedelta(hours=min(168, qty))
                )
                until = (datetime.now(timezone.utc) + delta).isoformat()
                UserManager.update_user_profile(
                    internal_id, {"proactive_snoozed_until": until}
                )
                return f"Paused proactive messages until {until}."
            UserManager.update_user_profile(
                internal_id, {"proactive_messaging_enabled": False}
            )
            return "Stopped proactive messages. Say `resume proactive messages` or use `/proactive enable` anytime."
        UserManager.update_user_profile(
            internal_id,
            {
                "proactive_messaging_enabled": True,
                "proactive_snoozed_until": None,
                "proactive_ignored_count": 0,
                "proactive_awaiting_response": False,
            },
        )
        return "Resumed proactive messages."

    targets = _explicit_streams_in_text(raw)

    if not targets and _DEMONSTRATIVE_RE.search(raw):
        # 1. Exact quoted Telegram/connector reply takes strict precedence (only for bot messages when known).
        quoted_stream = (
            _classify_stream_from_message(reply_to_text)
            if reply_to_from_bot is not False
            else None
        )
        if quoted_stream:
            targets = [quoted_stream]
        elif not reply_to_text:
            # 2. Fall back ONLY to the single most recent brief/discovery message.
            for msg in recent_assistant_messages:
                stream_id = _classify_stream_from_message(msg)
                if stream_id:
                    targets = [stream_id]
                    break

    if not targets:
        return None

    by_id = {spec[0]: spec for spec in _BRIEF_STREAMS}
    updates: dict[str, Any] = {}
    labels: list[str] = []
    target_val = False if is_stop else True
    for sid in targets:
        _, flag, label, _, _ = by_id[sid]
        updates[flag] = target_val
        if is_stop and sid in _STREAM_PENDING_CLEAR:
            updates[_STREAM_PENDING_CLEAR[sid]] = ""
        labels.append(label)

    # Clear legacy/hallucinated shadow keys so profile state stays consistent.
    profile = UserManager.get_user_profile(internal_id) or {}
    for stale_key in (
        "weather_updates_disabled",
        "news_updates_disabled",
        "stop_weather_news_trigger",
    ):
        if stale_key in profile:
            updates[stale_key] = False

    UserManager.update_user_profile(internal_id, updates)

    joined = " and ".join(labels)
    if is_stop:
        kept_note = ""
        if (
            "ai_scout" in targets
            and "morning_weather" not in targets
            and profile.get("morning_weather_enabled", False)
        ):
            kept_note = " Your morning weather briefs stay on."
        elif (
            "morning_weather" in targets
            and "ai_scout" not in targets
            and profile.get("ai_scout_enabled", False)
        ):
            kept_note = " Your other updates stay on."
        else:
            kept_note = " Your other updates remain unchanged."
        return f"Stopped {joined}.{kept_note}"
    return f"Resumed {joined}."
