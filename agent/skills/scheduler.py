# agent/skills/scheduler.py
"""
Reminders & Scheduling skill.

Allows users to set, list, and delete personal reminders that are
persisted in MongoDB.  The proactive messaging service polls this
store and delivers due reminders.

Natural-language examples handled
----------------------------------
  "remind me to call mom at 3pm"
  "set a reminder for 2026-04-01 at 09:00 – team standup"
  "remind me in 30 minutes to take my medication"
  "list my reminders"
  "delete reminder 3"
  "cancel all reminders"

MongoDB collection: ``reminders``
Document schema
---------------
{
    "_id": ObjectId,
    "internal_id": str,          # owner's internal user ID
    "platform": str,             # originating platform
    "message": str,              # reminder text
    "due_at": datetime (UTC),    # when to fire
    "created_at": datetime (UTC),
    "fired": bool,               # True once delivered
    "snooze_count": int,         # how many times snoozed
}
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

from utils.formatting import escape_markdown

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Lazy DB access (avoids import-time connection attempts in tests)
# ---------------------------------------------------------------------------


def _get_reminders_collection():
    """Return the MongoDB reminders collection."""
    from memory.database import mongo_db  # noqa: PLC0415

    return mongo_db.reminders


# ---------------------------------------------------------------------------
# Keyword / intent detection
# ---------------------------------------------------------------------------

_REMINDER_KEYWORDS = re.compile(
    r"^\s*(?:(?:back|returning) to [^,!?;.]{1,80},\s*)?"
    r"(?:(?:hey|hi|yo|hello|salut|coucou)[,:\-—– ]+(?:curie[,:\-—– ]+)?)?"
    r"(?:(?:quick(?:/urgent)?|urgent)\s*:\s*)?"
    r"(?:(?:whenever\s+you\s+(?:get|have)\s+a\s+(?:sec|second|moment|minute)|"
    r"s['’]il\s+(?:te|vous)\s+pla[îi]t)[,:\-—– ]+)?"
    r"(?:(?:please|(?:can|could|would|will) you(?: please)?)\s+)?"
    r"(?:remind me\b|alert me\b|notify me\b|ping me\b|"
    r"don['’]?t(?:\s+let\s+me)?\s+forget\b|schedule\s+|"
    r"(?:set|add|create)\s+(?:an?\s+)?(?:alarm|reminder)\b|"
    r"(?:new\s+)?reminder\s*:|i (?:need|want|would like)\s+(?:an?\s+)?reminder\b)",
    re.IGNORECASE,
)

_LIST_KEYWORDS = re.compile(
    r"\b(list|show|what are|get|view|display|all)\b.{0,30}\b(reminder|reminders|alarm|alarms)\b",
    re.IGNORECASE,
)

_DELETE_KEYWORDS = re.compile(
    r"\b(delete|remove|cancel|clear)\b.{0,30}\b(reminder|reminders|alarm|alarms)\b",
    re.IGNORECASE,
)

_NON_REQUEST_REMINDER_CONTEXT = re.compile(
    r"\b(?:already\s+awake|does(?:\s+not|n['’]t)\s+make\s+sense|"
    r"do(?:\s+not|n['’]t)\s+(?:set|create|need|want)|no\s+need\s+to\s+(?:set|create)|"
    r"why\s+(?:would|should)\s+(?:i|we|you))\b.{0,100}\b(?:alarm|reminder)\b|"
    r"\bremind\s+me\s+(?:(?:again|quick|real\s+quick|please|one\s+more\s+time)\s+)?"
    r"(?:who|what|where|why|how|which|if|whether|"
    r"about\s+(?:who|what|where|why)|the\s+name\b)\b",
    re.IGNORECASE,
)

_TIME_PATTERNS = [
    # "in 30 minutes", "in 2 hours", "in 1 day"
    re.compile(
        r"\bin\s+(?P<amount>\d+)\s+(?P<unit>minute|minutes|min|hour|hours|hr|day|days|week|weeks)\b",
        re.IGNORECASE,
    ),
    # "at 3pm", "at 14:30", "at 9:00 am"
    re.compile(
        r"\bat\s+(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm)?\b",
        re.IGNORECASE,
    ),
    # "tomorrow at …"
    re.compile(r"\btomorrow\b", re.IGNORECASE),
    # ISO-style "2026-04-01" or "04/01/2026"
    re.compile(
        r"\b(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})\b"
        r"|\b(?P<month2>\d{1,2})/(?P<day2>\d{1,2})/(?P<year2>\d{4})\b",
        re.IGNORECASE,
    ),
]


def is_reminder_query(text: str) -> bool:
    """Require a scheduling request, not incidental words such as 'no schedule'."""
    return bool(
        _REMINDER_KEYWORDS.search(text)
        and not _NON_REQUEST_REMINDER_CONTEXT.search(text)
    )


def _resolve_tz(tz_name: str | None):
    from zoneinfo import ZoneInfo

    if tz_name:
        try:
            return ZoneInfo(str(tz_name).strip())
        except Exception:
            pass
    return timezone.utc


def _parse_due_time(text: str, tz_name: str | None = None) -> Optional[datetime]:
    """
    Attempt to parse a due datetime from natural language in the user's timezone.
    Returns a timezone-aware UTC datetime, or None if unparseable.
    """
    now_utc = datetime.now(timezone.utc)
    user_tz = _resolve_tz(tz_name)
    now_local = now_utc.astimezone(user_tz)

    # "in N units"
    m = _TIME_PATTERNS[0].search(text)
    if m:
        amount = int(m.group("amount"))
        unit = m.group("unit").lower()
        if unit in ("minute", "minutes", "min"):
            return now_utc + timedelta(minutes=amount)
        if unit in ("hour", "hours", "hr"):
            return now_utc + timedelta(hours=amount)
        if unit in ("day", "days"):
            return now_utc + timedelta(days=amount)
        if unit in ("week", "weeks"):
            return now_utc + timedelta(weeks=amount)

    # "at HH[:MM] [am/pm]"
    m = _TIME_PATTERNS[1].search(text)
    if m:
        hour = int(m.group("hour"))
        minute = int(m.group("minute") or 0)
        ampm = (m.group("ampm") or "").lower()
        if ampm:
            if not 1 <= hour <= 12:
                return None
            if ampm == "pm" and hour < 12:
                hour += 12
            elif ampm == "am" and hour == 12:
                hour = 0
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None
        due_local = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if _TIME_PATTERNS[2].search(text):
            # "tomorrow at HH:MM" — always add exactly one day in user's local calendar
            due_local += timedelta(days=1)
        elif due_local <= now_local:
            # Time already passed today → schedule for tomorrow
            due_local += timedelta(days=1)
        return due_local.astimezone(timezone.utc)

    # "tomorrow" (without explicit time → next day, same local hour)
    if _TIME_PATTERNS[2].search(text):
        return (now_local + timedelta(days=1)).astimezone(timezone.utc)

    # ISO date "YYYY-MM-DD"
    m = _TIME_PATTERNS[3].search(text)
    if m:
        try:
            if m.group("year"):
                year, month, day = (
                    int(m.group("year")),
                    int(m.group("month")),
                    int(m.group("day")),
                )
            else:
                month, day, year = (
                    int(m.group("month2")),
                    int(m.group("day2")),
                    int(m.group("year2")),
                )
            return datetime(year, month, day, 9, 0, tzinfo=user_tz).astimezone(
                timezone.utc
            )
        except (ValueError, TypeError):
            pass

    return None


def _extract_reminder_message(text: str) -> str:
    """Extract the descriptive part of a reminder request."""
    # Strip leading trigger phrase (word boundary prevents eating "to" from "tomorrow")
    cleaned = re.sub(
        r"^\s*(?:remind me(?:\s+(?:to|about|that))?\b|set a reminder(?:\s+(?:for|to|that))?\b|"
        r"reminder:?|alert me(?:\s+(?:to|about))?\b|don[\'']?t forget to\b)\s*",
        "",
        text,
        flags=re.IGNORECASE,
    ).strip()

    # Strip trailing time clause ("at 3pm", "in 2 hours", "tomorrow")
    for pat in _TIME_PATTERNS:
        cleaned = pat.sub("", cleaned).strip()

    # Strip leading/trailing filler connectors left after removing the time clause
    cleaned = re.sub(r"^(?:to|about|that)\s+", "", cleaned, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r"\s*(–|-|at|in|on|by|before|after)\s*$", "", cleaned).strip()

    return cleaned or text.strip()


def parse_reminder_request(
    text: str, platform: str = "unknown", *, tz_name: str | None = None
) -> dict | None:
    """Return a typed reminder intent without mutating durable state."""
    if _DELETE_KEYWORDS.search(text):
        match = _DELETE_KEYWORDS.search(text)
        number = re.search(r"\b(\d+)\b", text[match.end() :]) if match else None
        return {
            "action": "reminder_delete",
            "params": {"index": int(number.group(1)) if number else 0},
            "needs_approval": True,
        }
    if _LIST_KEYWORDS.search(text):
        return {"action": "reminder_list", "params": {}, "needs_approval": False}
    if not is_reminder_query(text):
        return None
    due_at = _parse_due_time(text, tz_name=tz_name)
    if due_at is None:
        return {
            "action": "clarify",
            "params": {
                "message": "When should I remind you? For example: ‘remind me in 30 minutes’ or ‘tomorrow at 9am’."
            },
            "needs_approval": False,
        }
    return {
        "action": "reminder_create",
        "params": {
            "message": _extract_reminder_message(text) or "your reminder",
            "due_at": due_at.isoformat(),
            "platform": str(platform or "unknown"),
        },
        "needs_approval": True,
    }


# ---------------------------------------------------------------------------
# CRUD operations
# ---------------------------------------------------------------------------


def add_reminder(
    internal_id: str,
    platform: str,
    message: str,
    due_at: datetime,
) -> str:
    """
    Persist a new reminder and return a human-readable confirmation.
    """
    from memory.repositories import get_repositories

    reminder_id = get_repositories().reminders.create(
        internal_id, platform, message, due_at
    )
    try:
        from services.proactive_messaging import notify_reminder_scheduled

        notify_reminder_scheduled()
    except Exception:
        pass
    logger.info(
        "Reminder created id=%s for user=%s due=%s",
        reminder_id,
        internal_id,
        due_at,
    )

    tz_name = None
    try:
        from memory.users import UserManager

        tz_name = (UserManager.get_user_profile(internal_id) or {}).get("timezone")
    except Exception:
        tz_name = None
    if tz_name:
        local_due = due_at.astimezone(_resolve_tz(tz_name))
        due_str = local_due.strftime(
            f"%A, %b %d at %I:%M %p {local_due.tzname() or tz_name}"
        )
    else:
        due_str = due_at.strftime("%A, %b %d at %I:%M %p UTC")
    return f"⏰ Got it! I'll remind you to **{escape_markdown(message)}** on {due_str}."


def list_reminders(internal_id: str) -> str:
    """Return a formatted list of pending reminders for the user."""
    now = datetime.now(timezone.utc)
    from memory.repositories import get_repositories

    docs = get_repositories().reminders.upcoming(internal_id, now)

    if not docs:
        return "You have no upcoming reminders. 📅"

    lines = ["📋 **Your upcoming reminders:**\n"]
    for idx, doc in enumerate(docs, start=1):
        due_str = doc["due_at"].strftime("%a, %b %d at %I:%M %p UTC")
        lines.append(f"{idx}. {escape_markdown(doc['message'])} — _{due_str}_")
    return "\n".join(lines)


def delete_reminder(internal_id: str, index: Optional[int] = None) -> str:
    """
    Delete reminder(s).
    - If ``index`` is given, delete the Nth upcoming reminder.
    - If ``index`` is None, delete **all** pending reminders.
    """
    now = datetime.now(timezone.utc)
    from memory.repositories import get_repositories

    repository = get_repositories().reminders

    if index is None:
        count = repository.delete(internal_id)
        return (
            f"🗑️ Deleted all {count} reminder(s)."
            if count
            else "No reminders to delete."
        )

    docs = repository.upcoming(internal_id, now)
    if not docs or index < 1 or index > len(docs):
        return f"Couldn't find reminder #{index}. Use 'list my reminders' to see your current list."

    target = docs[index - 1]
    repository.delete(internal_id, target["_id"])
    return f"🗑️ Deleted reminder: _{escape_markdown(target['message'])}_"


def get_due_reminders(internal_id: str) -> list[dict]:
    """Return all fired=False reminders whose due_at <= now."""
    col = _get_reminders_collection()
    now = datetime.now(timezone.utc)
    docs = list(
        col.find({"internal_id": internal_id, "fired": False, "due_at": {"$lte": now}})
    )
    return docs


def mark_reminder_fired(reminder_id) -> None:
    """Mark a reminder as delivered."""
    from bson import ObjectId  # noqa: PLC0415

    col = _get_reminders_collection()
    col.update_one({"_id": ObjectId(str(reminder_id))}, {"$set": {"fired": True}})


# ---------------------------------------------------------------------------
# Main skill handler
# ---------------------------------------------------------------------------


async def handle_reminder_query(
    text: str,
    internal_id: str = "unknown",
    platform: str = "unknown",
) -> Optional[str]:
    """
    Parse a reminder-related message and return a response string.
    Returns None if the text is not a reminder intent.
    """
    if (
        not is_reminder_query(text)
        and not _LIST_KEYWORDS.search(text)
        and not _DELETE_KEYWORDS.search(text)
    ):
        return None

    # Deletion takes priority over listing (e.g. "cancel all reminders" contains "all"
    # which _LIST_KEYWORDS would otherwise match before deletion is checked).
    delete_match = _DELETE_KEYWORDS.search(text)
    if delete_match:
        # "delete reminder 2" → extract index
        num_match = re.search(r"\b(\d+)\b", text[delete_match.end() :])
        idx = int(num_match.group(1)) if num_match else None
        try:
            return delete_reminder(internal_id, idx)
        except Exception as exc:
            logger.error("Error deleting reminder: %s", exc)
            return "Sorry, I couldn't delete the reminder right now."

    # Listing
    if _LIST_KEYWORDS.search(text):
        try:
            return list_reminders(internal_id)
        except Exception as exc:
            logger.error("Error listing reminders: %s", exc)
            return "Sorry, I couldn't fetch your reminders right now."

    # Creation
    due_at = _parse_due_time(text)
    if due_at is None:
        # No parseable time → ask user
        return (
            "I'd love to set a reminder! When should I remind you? "
            "You can say something like 'remind me in 30 minutes' or 'remind me tomorrow at 9am'."
        )

    message = _extract_reminder_message(text)
    if not message:
        message = "your reminder"

    try:
        return add_reminder(internal_id, platform, message, due_at)
    except Exception as exc:
        logger.error("Error adding reminder: %s", exc)
        return "Sorry, I couldn't save your reminder right now. Please try again."
