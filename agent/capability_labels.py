"""Plain-English labels and prose sanitizer for internal tool identifiers.

Pure zero-dependency leaf module so response presentation, kernel planning,
and tooling error layers can all map internal snake_case capability names to
natural user-facing English without crossing architecture boundaries.
"""

from __future__ import annotations

import re

INTERNAL_TOOL_LABELS: dict[str, str] = {
    "gmail_send": "Gmail",
    "gmail_search": "Gmail",
    "gmail_read": "Gmail",
    "calendar_list": "Google Calendar",
    "calendar_create": "Google Calendar",
    "calendar_update": "Google Calendar",
    "calendar_delete": "Google Calendar",
    "google_calendar_list": "Google Calendar",
    "google_calendar_create": "Google Calendar",
    "google_calendar_update": "Google Calendar",
    "google_calendar_delete": "Google Calendar",
    "home_control": "smart-home control",
    "home_status": "smart-home status",
    "x_post": "X",
    "x_reply": "X",
    "x_dm_read": "X messages",
    "x_dm_send": "X messages",
    "x_search": "X search",
    "x_timeline": "X timeline",
    "market_research": "Market research and option analysis",
    "schwab_portfolio": "Charles Schwab portfolio",
    "reminder_create": "reminders",
    "reminder_list": "reminders",
    "reminder_delete": "reminders",
    "browser_open": "browser automation",
    "browser_snapshot": "browser automation",
    "browser_click": "browser automation",
    "browser_fill": "browser automation",
    "browser_close": "browser automation",
    "bus_arrivals": "live bus arrivals",
    "flight_track": "live flight tracking",
    "inspect_project": "project inspection",
    "ram_usage": "memory usage",
    "network_speed": "network speed",
    "calculator": "calculator",
    "memory_search": "saved memory",
    "capability_discovery": "capabilities",
    "coding_skill": "coding assistant",
    "scheduler_skill": "reminders",
    "send_message": "messaging",
    "email_send": "email",
}

NO_ARTICLE_LABELS: frozenset[str] = frozenset(
    {
        "Gmail",
        "Google Calendar",
        "X",
        "X messages",
        "X search",
        "X timeline",
        "reminders",
        "messaging",
        "email",
        "saved memory",
        "capabilities",
    }
)

PLURAL_LABELS: frozenset[str] = frozenset(
    {"reminders", "X messages", "capabilities", "live bus arrivals"}
)

_INTERNAL_TOOL_ALTERNATIVES = "|".join(
    re.escape(name) for name in sorted(INTERNAL_TOOL_LABELS, key=len, reverse=True)
)
_INTERNAL_TOOL_NAMES_PATTERN = re.compile(
    r"(?:\bthe\s+)?(?:`("
    + _INTERNAL_TOOL_ALTERNATIVES
    + r")`|(?<!\w)("
    + _INTERNAL_TOOL_ALTERNATIVES
    + r")(?!\w))(?:\s+(?:tool|capability|function|integration)\b)?",
    re.I,
)
_FENCED_OR_CODE_SPLIT = re.compile(r"(```[\s\S]*?(?:```|$))")


def humanize_capability_name(capability: str) -> str:
    """Return a clean plain-English label for an internal capability identifier."""
    raw = str(capability or "").strip()
    if not raw:
        return "that feature"
    key = raw.casefold()
    if key in INTERNAL_TOOL_LABELS:
        return INTERNAL_TOOL_LABELS[key]
    cleaned = key.replace("_skill", "").replace("_", " ").strip()
    return cleaned or "that feature"


def sanitize_internal_tool_identifiers(response: str, *, user_text: str = "") -> str:
    """Replace leaked internal snake_case tool names in prose with plain English.

    Fenced code blocks are untouched, and any identifier the user explicitly
    typed in *user_text* (e.g., debugging Curie's code) is preserved.
    """
    text = str(response or "")
    if not text or "_" not in text:
        return text
    user_lower = str(user_text or "").casefold()

    def _replace_match(match: re.Match[str]) -> str:
        ident = (match.group(1) or match.group(2) or "").casefold()
        if not ident or ident in user_lower:
            return match.group(0)
        label = INTERNAL_TOOL_LABELS.get(ident)
        if not label:
            return match.group(0)
        matched = match.group(0)
        has_the = matched.casefold().startswith("the ")
        if has_the and label not in NO_ARTICLE_LABELS:
            prefix = "The " if matched.startswith("The ") else "the "
            return f"{prefix}{label}"
        return label

    parts = _FENCED_OR_CODE_SPLIT.split(text)
    for idx in range(0, len(parts), 2):
        if "_" in parts[idx]:
            parts[idx] = _INTERNAL_TOOL_NAMES_PATTERN.sub(_replace_match, parts[idx])
    return "".join(parts)
