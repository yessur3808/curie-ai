"""Calendar window and natural event-creation parsing helpers."""

from __future__ import annotations

from datetime import datetime, timedelta
import os
import re
import sys
from zoneinfo import ZoneInfo


def _datetime_cls():
    router = sys.modules.get("agent.intent_router")
    return getattr(router, "datetime", datetime) if router is not None else datetime


def calendar_timezone(timezone_name=None):
    for name in (timezone_name, os.getenv("DEFAULT_TIMEZONE"), "UTC"):
        if not name:
            continue
        try:
            return ZoneInfo(str(name))
        except (ValueError, KeyError):
            continue
    return ZoneInfo("UTC")


def calendar_window(label: str, timezone_name=None) -> tuple[str, str]:
    """Resolve local calendar windows; named weeks use ISO Monday boundaries."""
    tz = calendar_timezone(timezone_name)
    now = _datetime_cls().now(tz)
    folded = label.casefold()
    if "tomorrow" in folded:
        start = (now + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        end = start + timedelta(days=1)
    elif re.search(r"\b(?:this|next)\s+week\b", folded):
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        start -= timedelta(days=start.weekday())
        if re.search(r"\bnext\s+week\b", folded):
            start += timedelta(days=7)
        end = start + timedelta(days=7)
    elif re.search(r"\b(?:week|seven days|next 7 days)\b", folded):
        start = now
        end = now + timedelta(days=7)
    elif re.search(r"\b(?:this|next)\s+month\b", folded):
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if re.search(r"\bnext\s+month\b", folded):
            start = (start + timedelta(days=32)).replace(day=1)
        end = (start + timedelta(days=32)).replace(day=1)
    elif re.search(r"\b(?:month|next 30 days)\b", folded):
        start = now
        end = now + timedelta(days=30)
    elif "today" in folded:
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
    else:
        start = now
        end = now + timedelta(days=7)
    return start.isoformat(), end.isoformat()


def analytics_days(label: str) -> int:
    if re.search(r"\b(?:7\s*days?|one\s+week|past\s+week|last\s+week)\b", label, re.I):
        return 7
    if re.search(
        r"\b(?:90\s*days?|three\s+months?|past\s+quarter|last\s+quarter)\b", label, re.I
    ):
        return 90
    return 30


def natural_calendar_create(command: str, timezone_name=None):
    """Parse common one-hour event phrasing; ambiguous writes remain clarifications."""
    from agent.intent_router import ToolRequest

    match = re.fullmatch(
        r"(?:please\s+)?(?:add|schedule|create|put)\s+(?:an?\s+)?"
        r"(?P<title>.+?)\s+"
        r"(?P<day>today|tomorrow|on\s+\d{4}-\d{2}-\d{2})\s+"
        r"at\s+(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm)?"
        r"(?:\s+(?:on|to|in)\s+(?:my\s+)?(?:google\s+)?calendar)?"
        r"(?:\s+for\s+(?P<duration>\d{1,3})\s*(?P<unit>minutes?|hours?))?"
        r"[.!?]?",
        command.strip(),
        re.I | re.S,
    )
    if not match or not re.search(
        r"\b(?:calendar|event|appointment|meeting|call|consultation|reservation)\b",
        command,
        re.I,
    ):
        return None
    tz = calendar_timezone(timezone_name)
    timezone_name = tz.key
    dt_cls = _datetime_cls()
    now = dt_cls.now(tz)
    day = match.group("day").casefold()
    if day == "tomorrow":
        event_date = (now + timedelta(days=1)).date()
    elif day == "today":
        event_date = now.date()
    else:
        try:
            event_date = dt_cls.strptime(day.removeprefix("on "), "%Y-%m-%d").date()
        except ValueError:
            return ToolRequest(
                "clarify", {"message": "What valid calendar date should I use?"}
            )
    hour = int(match.group("hour"))
    minute = int(match.group("minute") or 0)
    ampm = (match.group("ampm") or "").casefold()
    if ampm and not 1 <= hour <= 12:
        return ToolRequest("clarify", {"message": "What start time should I use?"})
    if ampm == "pm" and hour != 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        return ToolRequest("clarify", {"message": "What start time should I use?"})
    start = dt_cls.combine(event_date, dt_cls.min.time(), tzinfo=tz).replace(
        hour=hour, minute=minute
    )
    utc = ZoneInfo("UTC")
    if (
        start.astimezone(utc).astimezone(tz).replace(tzinfo=None)
        != start.replace(tzinfo=None)
        or start.replace(fold=0).utcoffset() != start.replace(fold=1).utcoffset()
    ):
        return ToolRequest(
            "clarify",
            {
                "message": "That local time is skipped or repeated by a daylight-saving change. Which unambiguous time should I use?"
            },
        )
    duration = int(match.group("duration") or 1)
    if match.group("unit") and match.group("unit").casefold().startswith("minute"):
        delta = timedelta(minutes=duration)
    else:
        delta = timedelta(hours=duration)
    if delta <= timedelta(0) or delta > timedelta(days=1):
        return ToolRequest(
            "clarify", {"message": "How long should the calendar event be?"}
        )
    title = re.sub(
        r"\s+(?:on|to|in)\s+(?:my\s+)?(?:google\s+)?calendar\s*$",
        "",
        match.group("title"),
        flags=re.I,
    ).strip()
    return ToolRequest(
        "calendar_create",
        {
            "summary": title,
            "start": start.isoformat(),
            "end": (start.astimezone(utc) + delta).astimezone(tz).isoformat(),
            "timezone": timezone_name,
            "description": "",
            "location": "",
        },
        needs_approval=True,
        explanation=f"add {title!r} to Google Calendar at {start.isoformat()}",
    )


__all__ = [
    "analytics_days",
    "calendar_timezone",
    "calendar_window",
    "natural_calendar_create",
]
