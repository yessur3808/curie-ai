# utils/session.py

from datetime import datetime, timedelta, timezone
import random
import time

# In-memory mapping from user_id to timestamp (when 'busy' expires)
user_busy_until = {}


def set_busy_temporarily(user_id, min_hours=2, max_hours=5, *, internal_id=None):
    """Set busy for a duration between min_hours and max_hours and persist snooze."""
    duration = random.uniform(
        min_hours * 3600, max_hours * 3600
    )  # nosec B311 - UX jitter, not security
    expiry = time.time() + duration
    user_busy_until[user_id] = expiry
    if internal_id:
        try:
            from memory.users import UserManager

            snooze_until = (
                datetime.now(timezone.utc) + timedelta(seconds=duration)
            ).isoformat()
            UserManager.update_user_profile(
                str(internal_id),
                {
                    "busy": True,
                    "proactive_snoozed_until": snooze_until,
                },
            )
        except Exception:
            pass


def is_user_busy(user_id):
    expiry = user_busy_until.get(user_id)
    if not expiry:
        return False
    if time.time() > expiry:
        del user_busy_until[user_id]
        return False
    return True


def clear_user_busy(user_id, *, internal_id=None):
    user_busy_until.pop(user_id, None)
    if internal_id:
        try:
            from memory.users import UserManager

            UserManager.update_user_profile(
                str(internal_id),
                {
                    "busy": False,
                    "proactive_snoozed_until": None,
                },
            )
        except Exception:
            pass


def small_talk_chance(user_id):
    """Reduce small talk if busy (5%), else normal (20%)."""
    return 0.05 if is_user_busy(user_id) else 0.2
