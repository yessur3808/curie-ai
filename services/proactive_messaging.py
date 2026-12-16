# services/proactive_messaging.py
"""
Proactive Messaging Service - Randomly checks in with users like a caring friend.

This service:
1. Schedules random check-ins throughout the day/week
2. Generates contextual, caring messages
3. Respects user preferences and busy status
4. Integrates with all connectors (Telegram, Discord, WhatsApp, API)
"""

import asyncio
from difflib import SequenceMatcher
import logging
import inspect
import os
import random
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Dict
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from memory import UserManager
from memory.session_store import get_session_manager
from services.proactive_companion import (  # noqa: F401
    _CHECK_IN_MESSAGES,
    _COMPANION_AWKWARD_LANGUAGE,
    _COMPANION_DRAFT_ATTEMPT_KEY,
    _COMPANION_DRAFT_QUEUE_KEY,
    _COMPANION_FALLBACKS,
    _COMPANION_LAST_CONTEXT_KEY,
    _COMPANION_META_LANGUAGE,
    _COMPANION_STAGED_LANGUAGE,
    _COMPANION_UNGROUNDED_HISTORY,
    _COMPANION_URL,
    _CONVERSATIONAL_FALLBACKS,
    _FORM_LIKE_COMPANION_QUESTION,
    _GROUNDED_FOLLOWUPS,
    _NON_TOPIC_TURN,
    _RELATIONAL_RISK,
    _ROBOTIC_COMPANION_STYLE,
    _SENSORY_CLAIM,
    _STOPWORDS,
    _WORD,
    _companion_draft_prompt,
    _companion_fallback,
    _context_signature,
    _grounded_companion_followup,
    _message_topic,
    _parse_utc,
    _thematic_user_history,
    _validate_model_companion_message,
)
from services.proactive_policy import delivery_allowed, delivery_updates

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Platform column mappings — single source of truth used by both the reminder
# delivery path and the proactive messaging eligibility check.
# ---------------------------------------------------------------------------

# Maps platform name → PostgreSQL column that holds the user's external ID.
_PLATFORM_TO_COL: dict = {
    "telegram": "telegram_id",
    "discord": "discord_id",
    "whatsapp": "whatsapp_id",
    "slack": "slack_id",
    "signal": "signal_id",
    "api": "api_id",
}

# Default order in which platforms are tried when no user preference is set.
_DEFAULT_PLATFORM_PRIORITY: list = [
    "telegram",
    "discord",
    "whatsapp",
    "slack",
    "signal",
    "api",
]

# Pre-built fully-static SQL queries per platform (no dynamic SQL construction).
_PLATFORM_QUERIES: dict[str, str] = {
    "telegram": "SELECT telegram_id FROM users WHERE internal_id = %s",
    "discord": "SELECT discord_id FROM users WHERE internal_id = %s",
    "whatsapp": "SELECT whatsapp_id FROM users WHERE internal_id = %s",
    "slack": "SELECT slack_id FROM users WHERE internal_id = %s",
    "signal": "SELECT signal_id FROM users WHERE internal_id = %s",
    "api": "SELECT api_id FROM users WHERE internal_id = %s",
}


def _hour_in_quiet_window(hour: int, start: int, end: int) -> bool:
    """Return whether *hour* is inside a possibly overnight quiet window."""
    hour, start, end = hour % 24, start % 24, end % 24
    if start == end:
        return False
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def _resolve_contact_channels(facts: dict) -> dict:
    """Extract contact-channel preferences from a user *facts* dict.

    Returns a normalised dict with three keys:

    ``platform_priority``
        Ordered list of platforms to try, most-preferred first.
        Only platforms present in :data:`_PLATFORM_TO_COL` are kept.

    ``blocked_platforms``
        ``frozenset`` of platform names the user does not want to be
        contacted on.

    ``account_priority``
        ``dict`` mapping platform name → ordered list of preferred
        account IDs.  An empty list means "use all registered IDs in
        database order".
    """
    cc = facts.get("contact_channels", {})
    raw_priority = cc.get("platform_priority", _DEFAULT_PLATFORM_PRIORITY)
    blocked = frozenset(cc.get("blocked_platforms", []))
    # Keep only known platforms and exclude blocked ones.
    priority = [p for p in raw_priority if p in _PLATFORM_TO_COL and p not in blocked]
    return {
        "platform_priority": priority,
        "blocked_platforms": blocked,
        "account_priority": dict(cc.get("account_priority", {})),
    }


_REMINDER_WAKE_LOCK = threading.Lock()
_REMINDER_WAKE_EVENTS: set[threading.Event] = set()


def notify_reminder_scheduled() -> None:
    """Wake any running ProactiveMessagingService loop so new reminders fire on time."""
    with _REMINDER_WAKE_LOCK:
        for ev in list(_REMINDER_WAKE_EVENTS):
            ev.set()


def _normalize_bandit_category(
    topic: str = "",
    *,
    enhancement: bool = False,
    autonomy: bool = False,
    open_source: bool = False,
    finding: bool = False,
    open_loop: bool = False,
) -> str:
    if enhancement:
        return "self_enhancement"
    if autonomy:
        return "bounded_autonomy"
    if open_source:
        return "open_source"
    if open_loop:
        return "open_loop"
    if finding:
        return "discovery"
    low = str(topic or "").casefold()
    if "deadline" in low or "reminder" in low or "agenda" in low:
        return "deadline"
    if "weather" in low or "portfolio" in low:
        return "cross_signal"
    return "check_in"


class ProactiveMessagingService:
    """
    Service that sends proactive, caring check-in messages to users.
    """

    # Maximum entries to keep in memory (prevents unbounded growth)
    # Memory estimate: ~100 bytes per entry = ~100KB for 1000 entries
    # This limit should be sufficient for most deployments while preventing memory issues
    MAX_CONTACT_HISTORY = 1000

    def __init__(self, workflow, connectors: Dict = None):
        """
        Initialize the proactive messaging service.

        Args:
            workflow: The active ChatWorkflow used by all connectors
            connectors: Dict mapping platform names to connector instances
        """
        self.workflow = workflow
        self.connectors = connectors or {}
        self.running = False
        self.thread = None
        self.check_interval = max(
            60, int(os.getenv("PROACTIVE_CHECK_INTERVAL", "3600"))
        )
        self.startup_delay = max(0, int(os.getenv("PROACTIVE_STARTUP_DELAY", "10")))
        self.message_probability = min(
            1.0, max(0.0, float(os.getenv("PROACTIVE_MESSAGE_PROBABILITY", "1.0")))
        )
        self._stop_event = threading.Event()
        self._worker_id = f"proactive-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._native_proactive_scheduled: dict[str, datetime] = {}

        # Tracking when we last messaged each user
        # Note: In production, this should be persisted to database
        # For now, using in-memory cache with size limit
        self.last_contact = {}
        self.last_contact_lock = threading.Lock()  # Thread-safe access
        self._generation_reasons: dict[str, str] = {}
        self._generation_topics: dict[str, str] = {}
        self._generation_finding_ids: dict[str, str] = {}
        self._generation_autonomy_report_ids: dict[str, str] = {}
        self._generation_enhancement_report_ids: dict[str, str] = {}
        self._generation_open_loops: dict[str, tuple[str, str]] = {}
        self._generation_bandit_categories: dict[str, str] = {}
        self._wake_event = threading.Event()
        self._reflection_threads: dict[str, threading.Thread] = {}
        self._reflection_threads_lock = threading.Lock()
        self._research_threads: dict[str, threading.Thread] = {}
        self._research_threads_lock = threading.Lock()
        self._open_source_threads: dict[str, threading.Thread] = {}
        self._open_source_threads_lock = threading.Lock()
        self._bounded_autonomy_threads: dict[str, threading.Thread] = {}
        self._bounded_autonomy_threads_lock = threading.Lock()
        self._self_enhancement_threads: dict[str, threading.Thread] = {}
        self._self_enhancement_threads_lock = threading.Lock()
        self._companion_draft_threads: dict[str, threading.Thread] = {}
        self._companion_draft_threads_lock = threading.Lock()
        self._companion_draft_state_lock = threading.Lock()
        self._companion_model_drafts_enabled = str(
            os.getenv("PROACTIVE_MODEL_DRAFTS_ENABLED", "true")
        ).strip().casefold() in {"1", "true", "yes", "on"}
        self._companion_draft_target = max(
            1, min(int(os.getenv("PROACTIVE_MODEL_DRAFT_QUEUE_TARGET", "3")), 5)
        )
        self._companion_draft_ttl_hours = max(
            2.0,
            min(float(os.getenv("PROACTIVE_MODEL_DRAFT_TTL_HOURS", "36")), 168.0),
        )
        self._companion_draft_idle_seconds = max(
            0,
            min(int(os.getenv("PROACTIVE_MODEL_DRAFT_IDLE_SECONDS", "300")), 86400),
        )

        # Public-source autonomous research is owner-scoped and independently
        # opt-in. Its occasional shares still pass through the ordinary
        # proactive quiet hours, delivery caps, and connector path below.
        from services.autonomous_learning import AutonomousLearningService
        from services.bounded_autonomy import BoundedAutonomyService
        from services.open_source_contributions import OpenSourceContributionService
        from services.self_enhancement import SelfEnhancementService

        self._autonomous_learning = AutonomousLearningService()
        self._bounded_autonomy = BoundedAutonomyService()
        self._self_enhancement = SelfEnhancementService()
        self._open_source_contributions = OpenSourceContributionService()

        # Cron job runner – started/stopped alongside this service
        self._cron_runner = None

        logger.info("ProactiveMessagingService initialized")

    def start(self):
        """Start the proactive messaging service in a background thread."""
        if self.running:
            logger.warning("ProactiveMessagingService already running")
            return

        self.running = True
        self._stop_event.clear()
        from services.assistant_background import AssistantBackgroundService

        self._assistant_background = AssistantBackgroundService(
            self.connectors, self._send_via_connector
        )
        self._assistant_background.start()
        self.thread = threading.Thread(target=self._run_service, daemon=True)
        self.thread.start()
        logger.info("✅ ProactiveMessagingService started")

        # Start the cron runner alongside
        try:
            from services.cron_runner import CronRunner  # noqa: PLC0415

            self._cron_runner = CronRunner(
                workflow=self.workflow, connectors=self.connectors
            )
            self._cron_runner.start()
            logger.info("✅ CronRunner started")
        except Exception as e:
            logger.warning("CronRunner could not start: %s", e)

    def stop(self):
        """Stop the proactive messaging service."""
        self.running = False
        self._stop_event.set()
        self._wake_event.set()
        with _REMINDER_WAKE_LOCK:
            _REMINDER_WAKE_EVENTS.discard(self._wake_event)
        if getattr(self, "_assistant_background", None):
            self._assistant_background.stop()
        if self.thread:
            self.thread.join(timeout=5)

        if self._cron_runner is not None:
            try:
                self._cron_runner.stop()
            except Exception as e:
                logger.warning("CronRunner stop error: %s", e)
            self._cron_runner = None

        logger.info("ProactiveMessagingService stopped")

    def _run_service(self):
        """Main service loop that runs in background thread."""
        logger.info("ProactiveMessagingService loop started")
        with _REMINDER_WAKE_LOCK:
            _REMINDER_WAKE_EVENTS.add(self._wake_event)

        if self._stop_event.wait(self.startup_delay):
            return

        try:
            while self.running:
                try:
                    # Run async check in sync thread
                    asyncio.run(self._check_and_send_messages())
                except Exception as e:
                    logger.error(
                        f"Error in proactive messaging loop: {e}", exc_info=True
                    )

                delay = float(self.check_interval)
                try:
                    from agent.task_engine import next_due, use_native

                    if use_native():
                        candidates = [next_due("reminder"), next_due("proactive")]
                        due = min(item for item in candidates if item is not None)
                        remaining = (due - datetime.now(timezone.utc)).total_seconds()
                        if remaining <= 0:
                            # Avoid 4 Hz busy-spinning if an overdue item remained
                            # unclaimed or failed during the tick that just ran.
                            delay = min(delay, 10.0)
                        else:
                            delay = min(delay, max(0.5, remaining))
                except (ValueError, RuntimeError):
                    pass
                try:
                    from memory.local_store import due_reminders

                    upcoming_check = due_reminders(
                        datetime.now(timezone.utc) + timedelta(seconds=delay)
                    )
                    if upcoming_check:
                        earliest = min(doc["due_at"] for doc in upcoming_check)
                        rem_s = (earliest - datetime.now(timezone.utc)).total_seconds()
                        delay = min(delay, max(0.5, rem_s))
                except Exception:
                    pass
                # Wait interruptibly so shutdown or newly scheduled reminders wake promptly.
                self._wake_event.clear()
                if self._stop_event.is_set():
                    break
                if self._wake_event.wait(delay):
                    if self._stop_event.is_set():
                        break
                    continue
                if self._stop_event.is_set():
                    break
        finally:
            with _REMINDER_WAKE_LOCK:
                _REMINDER_WAKE_EVENTS.discard(self._wake_event)

    async def _check_and_send_messages(self):
        """Check all users and send proactive messages / due reminders if appropriate."""
        try:
            # Clean up old contact history periodically
            self._cleanup_old_contacts()

            # Deliver any due reminders first (time-sensitive)
            await self._deliver_due_reminders()

            # Get all users who have the proactive_messaging preference enabled
            # For now, we'll check users from recent conversations
            users = self._get_eligible_users()

            # Draft companion messages away from the delivery path. The send
            # loop consumes a validated cached draft instantly and never waits
            # for model loading or inference.
            if self.running:
                self._run_companion_prefetch(users)

            # Research is independent of proactive delivery: an owner may keep
            # the source-linked journal running while proactive sharing is off.
            self._run_autonomous_learning(self._get_autonomous_learning_users())
            self._run_open_source_contributions(
                self._get_open_source_contribution_users()
            )
            self._run_bounded_autonomy(self._get_bounded_autonomy_users())
            self._run_self_enhancement(self._get_self_enhancement_users())
            if self.running and users:
                self._run_memory_reflections(users)

            from agent.task_engine import (
                claim_scheduled,
                complete_scheduled,
                upsert_scheduled,
                use_native,
            )

            if use_native():
                now = datetime.now(timezone.utc)
                scheduled_cache = getattr(self, "_native_proactive_scheduled", None)
                if scheduled_cache is None:
                    scheduled_cache = {}
                    self._native_proactive_scheduled = scheduled_cache
                for user_info in users:
                    internal_id = str(user_info.get("internal_id") or "")
                    platform = str(user_info.get("platform") or "")
                    if not internal_id or not platform:
                        continue
                    work_id = f"proactive:{internal_id}:{platform}"
                    known_due = scheduled_cache.get(work_id)
                    if known_due is not None and known_due > now:
                        continue
                    upsert_scheduled(
                        {
                            "id": work_id,
                            "owner_id": internal_id,
                            "kind": "proactive",
                            "schedule_type": "once",
                            "due_at_ms": int(now.timestamp() * 1000),
                            "payload": user_info,
                            "max_attempts": 3,
                        }
                    )
                claimed = claim_scheduled(
                    worker_id=self._worker_id,
                    kind="proactive",
                    lease_ms=120_000,
                    limit=100,
                )
                for work in claimed:
                    user_info = dict(work.get("payload") or {})
                    try:
                        await self._maybe_send_proactive_message(user_info)
                        complete_scheduled(
                            work["id"],
                            worker_id=self._worker_id,
                            lease_token=work["lease_token"],
                            success=True,
                        )
                        interval = max(
                            1.0,
                            float(user_info.get("proactive_interval_hours", 24)),
                        )
                        profile = (
                            UserManager.get_user_profile(
                                str(user_info.get("internal_id"))
                            )
                            or {}
                        )
                        delay = (
                            timedelta(seconds=self.check_interval)
                            if profile.get("proactive_opportunity_only")
                            else timedelta(hours=interval)
                        )
                        due = datetime.now(timezone.utc) + delay
                        upsert_scheduled(
                            {
                                "id": work["id"],
                                "owner_id": str(user_info.get("internal_id")),
                                "kind": "proactive",
                                "schedule_type": "once",
                                "due_at_ms": int(due.timestamp() * 1000),
                                "payload": user_info,
                                "max_attempts": 3,
                            }
                        )
                        scheduled_cache[str(work["id"])] = due
                    except Exception as exc:
                        scheduled_cache[str(work["id"])] = datetime.now(
                            timezone.utc
                        ) + timedelta(seconds=300)
                        complete_scheduled(
                            work["id"],
                            worker_id=self._worker_id,
                            lease_token=work["lease_token"],
                            success=False,
                            error=str(exc),
                            retry_delay_ms=300_000,
                        )
                        logger.error(
                            "Error sending proactive message to user %s: %s",
                            user_info.get("internal_id"),
                            exc,
                            exc_info=True,
                        )
                return

            for user_info in users:
                try:
                    await self._maybe_send_proactive_message(user_info)
                except Exception as e:
                    logger.error(
                        f"Error sending proactive message to user {user_info.get('internal_id')}: {e}",
                        exc_info=True,
                    )

        except Exception as e:
            logger.error(
                f"Error checking users for proactive messaging: {e}", exc_info=True
            )

    async def _deliver_due_reminders(self):
        """Check MongoDB for due reminders and deliver them to users."""
        try:
            from datetime import timezone as tz_module
            from memory.repositories import get_repositories

            now = datetime.now(tz_module.utc)
            repositories = get_repositories()
            due_docs = repositories.reminders.due(now)

            if not due_docs:
                return

            logger.info("Found %d due reminder(s) to deliver", len(due_docs))

            for doc in due_docs:
                try:
                    internal_id = doc.get("internal_id")
                    platform = doc.get("platform", "unknown")
                    message_text = doc.get("message", "your reminder")
                    # Apply platform-appropriate formatting (WhatsApp needs plain text)
                    from utils.formatting import (
                        format_for_platform,
                        escape_markdown,
                    )  # noqa: PLC0415

                    escaped_message_text = escape_markdown(str(message_text))
                    reminder_msg = format_for_platform(
                        f"⏰ Reminder: **{escaped_message_text}**", platform
                    )

                    # Fetch the user's contact-channel preferences so we can
                    # respect their platform priority and blocked-platform list.
                    try:
                        user_facts = UserManager.get_user_profile(internal_id) or {}
                    except Exception:
                        user_facts = {}
                    cc = _resolve_contact_channels(user_facts)

                    if platform in cc["blocked_platforms"]:
                        # The user has opted out of this platform — try their
                        # next preferred platform instead.
                        logger.info(
                            "Reminder %s: platform=%r is blocked for user %s; trying fallback platforms",
                            doc["_id"],
                            platform,
                            internal_id,
                        )
                        fallback_platforms = [
                            p
                            for p in cc["platform_priority"]
                            if p != platform and p not in cc["blocked_platforms"]
                        ]
                    else:
                        # Honour the reminder's platform; ensure it comes first.
                        fallback_platforms = [platform] + [
                            p
                            for p in cc["platform_priority"]
                            if p != platform and p not in cc["blocked_platforms"]
                        ]

                    delivered = False
                    for attempt_platform in fallback_platforms:
                        connector = self.connectors.get(attempt_platform)
                        if not connector:
                            continue

                        platform_col = _PLATFORM_TO_COL.get(attempt_platform)
                        if platform_col is None:
                            continue

                        external_user_ids = []
                        try:
                            external_id = repositories.identities.get_external_id(
                                str(internal_id), attempt_platform
                            )
                            external_user_ids = [external_id] if external_id else []
                        except Exception as db_err:
                            logger.warning(
                                "Could not look up external_user_id for reminder: %s",
                                db_err,
                            )

                        # Order account IDs by the user's per-platform preference.
                        preferred_ids = cc["account_priority"].get(attempt_platform, [])
                        if preferred_ids:
                            ordered_ids = preferred_ids + [
                                i for i in external_user_ids if i not in preferred_ids
                            ]
                        else:
                            ordered_ids = external_user_ids

                        for ext_uid in ordered_ids:
                            if await self._send_via_connector(
                                connector, ext_uid, reminder_msg
                            ):
                                delivered = True
                                break  # stop after first successful account
                            else:
                                logger.warning(
                                    "Delivery failed for reminder %s to uid=%s (internal_id=%s, platform=%s)",
                                    doc["_id"],
                                    ext_uid,
                                    internal_id,
                                    attempt_platform,
                                )

                        if delivered:
                            break  # stop after first successful platform

                    if not delivered and not fallback_platforms:
                        logger.warning(
                            "No connector available for platform=%s — reminder not delivered (internal_id=%s)",
                            platform,
                            internal_id,
                        )

                    # Only mark as fired after a confirmed successful delivery so
                    # the reminder is retried on the next loop cycle if delivery
                    # failed.  To prevent an infinite retry loop for permanently
                    # undeliverable reminders (e.g. user removed), we also track
                    # attempt_count and give up after a configurable maximum.
                    _MAX_REMINDER_ATTEMPTS = int(
                        os.getenv("REMINDER_MAX_ATTEMPTS", "5")
                    )
                    attempt_count = doc.get("attempt_count", 0)
                    if delivered:
                        repositories.reminders.mark_fired(doc["_id"])
                        logger.info(
                            "Reminder %s marked as fired (internal_id=%s)",
                            doc["_id"],
                            internal_id,
                        )
                    elif attempt_count + 1 >= _MAX_REMINDER_ATTEMPTS:
                        repositories.reminders.mark_fired(doc["_id"], failed=True)
                        logger.warning(
                            "Reminder %s abandoned after %d failed attempt(s) — marked fired/failed",
                            doc["_id"],
                            attempt_count + 1,
                        )
                    else:
                        repositories.reminders.record_attempt(
                            doc["_id"], datetime.now(tz_module.utc)
                        )
                        logger.debug(
                            "Reminder %s delivery attempt %d recorded — will retry next cycle",
                            doc["_id"],
                            attempt_count + 1,
                        )

                except Exception as rem_err:
                    logger.error(
                        "Error delivering reminder %s: %s", doc.get("_id"), rem_err
                    )

        except Exception as exc:
            logger.debug("_deliver_due_reminders skipped (non-critical): %s", exc)

    def _get_eligible_users(self):
        """
        Get list of users eligible for proactive messaging.
        Returns list of dicts with user info.

        Queries MongoDB for users with proactive_messaging_enabled=true
        and joins with PostgreSQL to get platform-specific IDs.

        Returns:
            List[Dict]: Each dict contains:
                - internal_id: UUID string
                - platform: 'telegram', 'discord', 'whatsapp', or 'api'
                - external_user_id: Platform-specific user ID
                - proactive_interval_hours: User's preferred interval (default: 24)
                - timezone: User's timezone (default: 'UTC')
                - busy: User's busy status (default: False)
        """
        from memory.repositories import get_repositories

        try:
            eligible = []
            seen = set()
            for user in get_repositories().profiles.list_with_identities():
                facts = user.get("facts", {})
                key = (str(user.get("internal_id")), user.get("platform"))
                if key in seen or not facts.get("proactive_messaging_enabled", False):
                    continue
                if (
                    facts.get("busy", False)
                    or user.get("platform") not in self.connectors
                ):
                    continue
                channels = _resolve_contact_channels(facts)
                if user.get("platform") not in channels["platform_priority"]:
                    continue
                delivery_channels = set(facts.get("proactive_delivery_channels", []))
                if delivery_channels and user.get("platform") not in delivery_channels:
                    continue
                seen.add(key)
                eligible.append(
                    {
                        "internal_id": user["internal_id"],
                        "platform": user["platform"],
                        "external_user_id": user["external_user_id"],
                        "proactive_interval_hours": facts.get(
                            "proactive_interval_hours", 24
                        ),
                        "timezone": facts.get("timezone") or "UTC",
                        "busy": False,
                    }
                )
            logger.info(
                "Found %d users eligible for proactive messaging via %s repositories",
                len(eligible),
                get_repositories().backend,
            )
            return eligible
        except Exception as exc:
            logger.error("Error querying eligible users: %s", exc, exc_info=True)
            return []

    def _run_memory_reflections(self, users: list[dict]) -> None:
        """Schedule daily episodic reflection + embedding backfill per active owner."""
        seen: set[str] = set()
        for user_info in users:
            owner_id = str(user_info.get("internal_id") or "").strip()
            if not owner_id or owner_id in seen:
                continue
            seen.add(owner_id)
            with self._reflection_threads_lock:
                active = self._reflection_threads.get(owner_id)
                if active is not None and active.is_alive():
                    continue
                thread = threading.Thread(
                    target=self._run_memory_reflection_owner,
                    args=(owner_id,),
                    daemon=True,
                    name=f"curie-reflection-{owner_id[:8]}",
                )
                self._reflection_threads[owner_id] = thread
                thread.start()

    def _run_memory_reflection_owner(self, owner_id: str) -> None:
        try:
            profile = UserManager.get_user_profile(owner_id) or {}
            if profile.get("memory_enabled") is False:
                return
            from memory.reflection import run_owner_reflection

            result = run_owner_reflection(owner_id, period="daily")
            if result.get("ran"):
                logger.info(
                    "Daily reflection completed for %s (fts=%s, emb=%s, sources=%s)",
                    owner_id,
                    result.get("fts_indexed", 0),
                    result.get("embeddings_indexed", 0),
                    result.get("source_count", 0),
                )
        except Exception as exc:
            logger.debug("Daily memory reflection skipped for %s: %s", owner_id, exc)
        finally:
            with self._reflection_threads_lock:
                self._reflection_threads.pop(owner_id, None)

    def _get_autonomous_learning_users(self) -> list[dict]:
        """Return one identity row per owner opted into autonomous research."""
        from memory.repositories import get_repositories

        try:
            eligible = []
            seen: set[str] = set()
            for user in get_repositories().profiles.list_with_identities():
                internal_id = str(user.get("internal_id") or "")
                facts = user.get("facts") or {}
                if (
                    not internal_id
                    or internal_id in seen
                    or not facts.get("autonomous_learning_enabled", False)
                ):
                    continue
                seen.add(internal_id)
                eligible.append(
                    {
                        "internal_id": internal_id,
                        "timezone": facts.get("timezone") or "UTC",
                    }
                )
            return eligible
        except Exception as exc:
            logger.error(
                "Error querying autonomous-learning users: %s", exc, exc_info=True
            )
            return []

    def _run_autonomous_learning(self, users: list[dict]) -> None:
        """Launch due research away from the latency-sensitive messaging loop."""
        for user in users:
            internal_id = str(user.get("internal_id") or "")
            if not internal_id:
                continue
            with self._research_threads_lock:
                active = self._research_threads.get(internal_id)
                if active and active.is_alive():
                    continue
                thread = threading.Thread(
                    target=self._run_autonomous_learning_owner,
                    args=(internal_id,),
                    name=f"curie-research-{internal_id[:8]}",
                    daemon=True,
                )
                self._research_threads[internal_id] = thread
                thread.start()

    def _run_autonomous_learning_owner(self, internal_id: str) -> None:
        try:
            profile = UserManager.get_user_profile(internal_id) or {}
            created = asyncio.run(
                self._autonomous_learning.run_due(internal_id, profile=profile)
            )
            if created:
                logger.info(
                    "Autonomous research saved %d finding(s) for owner %s",
                    len(created),
                    internal_id,
                )
        except Exception as exc:
            logger.error(
                "Autonomous research failed for owner %s: %s",
                internal_id,
                exc,
                exc_info=True,
            )
        finally:
            with self._research_threads_lock:
                self._research_threads.pop(internal_id, None)

    def _get_bounded_autonomy_users(self) -> list[dict]:
        """Return owners who explicitly enabled bounded repository maintenance."""
        from memory.repositories import get_repositories

        try:
            users = []
            seen: set[str] = set()
            for user in get_repositories().profiles.list_with_identities():
                internal_id = str(user.get("internal_id") or "")
                facts = user.get("facts") or {}
                if (
                    internal_id
                    and internal_id not in seen
                    and facts.get("bounded_autonomy_enabled", False)
                ):
                    seen.add(internal_id)
                    users.append({"internal_id": internal_id})
            return users
        except Exception as exc:
            logger.error("Error querying bounded-autonomy users: %s", exc)
            return []

    def _run_bounded_autonomy(self, users: list[dict]) -> None:
        """Launch due maintenance away from latency-sensitive conversations."""
        for user in users:
            internal_id = str(user.get("internal_id") or "")
            if not internal_id:
                continue
            with self._bounded_autonomy_threads_lock:
                active = self._bounded_autonomy_threads.get(internal_id)
                if active and active.is_alive():
                    continue
                thread = threading.Thread(
                    target=self._run_bounded_autonomy_owner,
                    args=(internal_id,),
                    name=f"curie-autonomy-{internal_id[:8]}",
                    daemon=True,
                )
                self._bounded_autonomy_threads[internal_id] = thread
                thread.start()

    def _run_bounded_autonomy_owner(self, internal_id: str) -> None:
        try:
            profile = UserManager.get_user_profile(internal_id) or {}
            report = self._bounded_autonomy.run_due(internal_id, profile)
            if report:
                logger.info(
                    "Bounded autonomy completed with %s for owner %s",
                    report.get("status"),
                    internal_id,
                )
        except Exception as exc:
            logger.warning(
                "Bounded autonomy failed safely for owner %s: %s",
                internal_id,
                exc,
            )
        finally:
            with self._bounded_autonomy_threads_lock:
                self._bounded_autonomy_threads.pop(internal_id, None)

    def _get_self_enhancement_users(self) -> list[dict]:
        """Return owners with continuous self-enhancement enabled."""
        from agent.tooling import policies
        from memory.repositories import get_repositories
        from services.self_enhancement import _default_enabled_from_env

        default_on = _default_enabled_from_env()
        try:
            users = []
            seen: set[str] = set()
            for user in get_repositories().profiles.list_with_identities():
                internal_id = str(user.get("internal_id") or "")
                if not internal_id or internal_id in seen:
                    continue
                facts = user.get("facts") or {}
                flag = facts.get("self_enhancement_enabled")
                enabled = (
                    bool(flag)
                    if flag is not None
                    else (default_on and policies.is_master(internal_id))
                )
                if enabled and policies.is_master(internal_id):
                    seen.add(internal_id)
                    users.append({"internal_id": internal_id})
            return users
        except Exception as exc:
            logger.error("Error querying self-enhancement users: %s", exc)
            return []

    def _run_self_enhancement(self, users: list[dict]) -> None:
        """Launch due continuous self-enhancement cycles away from interactive turns."""
        for user in users:
            internal_id = str(user.get("internal_id") or "")
            if not internal_id:
                continue
            with self._self_enhancement_threads_lock:
                active = self._self_enhancement_threads.get(internal_id)
                if active and active.is_alive():
                    continue
                thread = threading.Thread(
                    target=self._run_self_enhancement_owner,
                    args=(internal_id,),
                    name=f"curie-enhance-{internal_id[:8]}",
                    daemon=True,
                )
                self._self_enhancement_threads[internal_id] = thread
                thread.start()

    def _run_self_enhancement_owner(self, internal_id: str) -> None:
        try:
            profile = UserManager.get_user_profile(internal_id) or {}
            report = self._self_enhancement.run_due(internal_id, profile)
            if report:
                logger.info(
                    "Self-enhancement cycle completed with %s for owner %s (discovered=%s, preview=%s)",
                    report.get("status"),
                    internal_id,
                    report.get("discovered_count", 0),
                    report.get("preview_id") or "none",
                )
        except Exception as exc:
            logger.warning(
                "Self-enhancement failed safely for owner %s: %s",
                internal_id,
                exc,
            )
        finally:
            with self._self_enhancement_threads_lock:
                self._self_enhancement_threads.pop(internal_id, None)

    def _get_open_source_contribution_users(self) -> list[dict]:
        """Return owners who explicitly enabled proactive repository discovery."""
        from memory.repositories import get_repositories

        try:
            users = []
            seen: set[str] = set()
            for user in get_repositories().profiles.list_with_identities():
                internal_id = str(user.get("internal_id") or "")
                facts = user.get("facts") or {}
                if (
                    internal_id
                    and internal_id not in seen
                    and facts.get("open_source_contributions_enabled", False)
                ):
                    seen.add(internal_id)
                    users.append({"internal_id": internal_id})
            return users
        except Exception as exc:
            logger.error("Error querying open-source contribution users: %s", exc)
            return []

    def _run_open_source_contributions(self, users: list[dict]) -> None:
        for user in users:
            internal_id = str(user.get("internal_id") or "")
            if not internal_id:
                continue
            with self._open_source_threads_lock:
                active = self._open_source_threads.get(internal_id)
                if active and active.is_alive():
                    continue
                thread = threading.Thread(
                    target=self._run_open_source_contribution_owner,
                    args=(internal_id,),
                    name=f"curie-opensource-{internal_id[:8]}",
                    daemon=True,
                )
                self._open_source_threads[internal_id] = thread
                thread.start()

    def _run_open_source_contribution_owner(self, internal_id: str) -> None:
        try:
            profile = UserManager.get_user_profile(internal_id) or {}
            preview = self._open_source_contributions.run_due(internal_id, profile)
            if preview:
                logger.info(
                    "Prepared open-source contribution preview %s for owner %s",
                    preview["id"],
                    internal_id,
                )
        except Exception as exc:
            logger.warning(
                "Open-source contribution discovery failed for owner %s: %s",
                internal_id,
                exc,
            )
        finally:
            with self._open_source_threads_lock:
                self._open_source_threads.pop(internal_id, None)

    @staticmethod
    def _companion_context(
        platform: str, internal_id: str
    ) -> tuple[list[str], list[str]]:
        from utils.temporal_context import recent_rows

        rows = recent_rows(
            get_session_manager().get_history(platform, internal_id)[-12:]
        )
        user_history = _thematic_user_history(
            [
                str(row.get("content") or "").strip()
                for row in rows
                if row.get("role") == "user" and str(row.get("content") or "").strip()
            ]
        )[-4:]
        recent_assistant = [
            str(row.get("content") or "").strip()
            for row in rows
            if row.get("role") == "assistant" and str(row.get("content") or "").strip()
        ][-6:]
        return user_history, recent_assistant

    @staticmethod
    def _clean_companion_drafts(
        profile: dict,
        user_history: list[str],
        recent_assistant: list[str],
        now: datetime,
    ) -> list[dict]:
        current_signature = _context_signature(user_history)
        excluded_topics = {
            str(topic).strip().casefold()
            for topic in profile.get("proactive_avoid_topics", [])
            if str(topic).strip()
        }
        clean_drafts = []
        seen_messages = set()
        for raw in profile.get(_COMPANION_DRAFT_QUEUE_KEY, []):
            if not isinstance(raw, dict):
                continue
            expires_at = _parse_utc(raw.get("expires_at"))
            if expires_at is None or expires_at <= now:
                continue
            # Pre-generated "today/this evening" greetings cannot cross a local day.
            from utils.temporal_context import local_now

            created_at = _parse_utc(raw.get("created_at"))
            if (
                created_at is None
                or local_now(profile, created_at).date()
                != local_now(profile, now).date()
            ):
                continue
            draft_signature = str(raw.get("context_signature") or "")
            if draft_signature and draft_signature != current_signature:
                continue
            topic = str(raw.get("topic") or "model companion message")[:80]
            if any(excluded in topic.casefold() for excluded in excluded_topics):
                continue
            try:
                message = _validate_model_companion_message(
                    str(raw.get("message") or ""), recent_assistant
                )
            except ValueError:
                continue
            normalized = message.casefold()
            if normalized in seen_messages:
                continue
            seen_messages.add(normalized)
            clean_drafts.append(
                {
                    **raw,
                    "message": message,
                    "topic": topic,
                }
            )
        return clean_drafts

    def _pop_companion_draft(
        self,
        internal_id: str,
        profile: dict,
        user_history: list[str],
        recent_assistant: list[str],
    ) -> tuple[str, str] | None:
        now = datetime.now(timezone.utc)
        with self._companion_draft_state_lock:
            drafts = self._clean_companion_drafts(
                profile, user_history, recent_assistant, now
            )
            if not drafts:
                return None
            selected = drafts.pop(0)
            selected_signature = str(selected.get("context_signature") or "")
            if selected_signature:
                drafts = [
                    draft
                    for draft in drafts
                    if str(draft.get("context_signature") or "") != selected_signature
                ]
            updates = {_COMPANION_DRAFT_QUEUE_KEY: drafts}
            if selected_signature:
                updates[_COMPANION_LAST_CONTEXT_KEY] = selected_signature
            try:
                UserManager.update_user_profile(internal_id, updates)
            except Exception as exc:
                logger.warning("Could not consume companion draft safely: %s", exc)
                return None
        return str(selected["topic"]), str(selected["message"])

    def _run_companion_prefetch(self, users: list[dict]) -> None:
        """Start at most one low-priority draft worker per companion-mode owner."""
        if not self._companion_model_drafts_enabled:
            return
        now = datetime.now(timezone.utc)
        seen: set[str] = set()
        for user in users:
            internal_id = str(user.get("internal_id") or "")
            platform = str(user.get("platform") or "")
            if not internal_id or not platform or internal_id in seen:
                continue
            seen.add(internal_id)
            try:
                profile = UserManager.get_user_profile(internal_id) or {}
                if profile.get("proactive_style") != "companion" or profile.get(
                    "proactive_opportunity_only"
                ):
                    continue
                attempt = profile.get(_COMPANION_DRAFT_ATTEMPT_KEY) or {}
                next_retry = _parse_utc(attempt.get("next_retry_at"))
                if next_retry and next_retry > now:
                    continue
                last_interaction = _parse_utc(profile.get("last_user_interaction_at"))
                if (
                    last_interaction
                    and (now - last_interaction).total_seconds()
                    < self._companion_draft_idle_seconds
                ):
                    continue
                user_history, recent_assistant = self._companion_context(
                    platform, internal_id
                )
                drafts = self._clean_companion_drafts(
                    profile, user_history, recent_assistant, now
                )
                if len(drafts) >= self._companion_draft_target:
                    continue
            except Exception as exc:
                logger.debug("Companion draft prefetch check failed: %s", exc)
                continue
            with self._companion_draft_threads_lock:
                active = self._companion_draft_threads.get(internal_id)
                if active and active.is_alive():
                    continue
                thread = threading.Thread(
                    target=self._generate_companion_draft_owner,
                    args=(internal_id, platform),
                    name=f"curie-companion-draft-{internal_id[:8]}",
                    daemon=True,
                )
                self._companion_draft_threads[internal_id] = thread
                thread.start()

    def _generate_companion_draft_owner(self, internal_id: str, platform: str) -> None:
        """Generate and persist one model-written draft outside the send path."""
        now = datetime.now(timezone.utc)
        try:
            profile = UserManager.get_user_profile(internal_id) or {}
            if profile.get("proactive_style") != "companion":
                return
            user_history, recent_assistant = self._companion_context(
                platform, internal_id
            )
            generation_user_history = user_history
            current_signature = _context_signature(user_history)
            if (
                current_signature
                and str(profile.get(_COMPANION_LAST_CONTEXT_KEY) or "")
                == current_signature
            ):
                generation_user_history = []
            prompt = _companion_draft_prompt(
                persona=getattr(self.workflow, "persona", {}) or {},
                timezone_name=str(profile.get("timezone") or "UTC"),
                now=now,
                user_history=generation_user_history,
                recent_assistant=recent_assistant,
            )
            from llm.providers import ask_best_provider
            from services.resource_governor import resource_governor
            from services.self_diagnostics import diagnostic_monitor

            budget = resource_governor.admit(
                "proactive_messaging",
                internal_id,
                96,
                preferred_model=os.getenv("PROACTIVE_MODEL_DRAFT_ROLE", "npu").strip()
                or "npu",
                fallback_model="fast",
                diagnostics=diagnostic_monitor.snapshot(owner_id=internal_id, limit=50),
            )
            if not budget.allowed:
                logger.info(
                    "Companion draft paused by resource governor: %s", budget.reason
                )
                return

            message = ""
            last_validation_error: ValueError | None = None
            generation_started = time.perf_counter()
            for _attempt in range(2):
                response = ask_best_provider(
                    prompt,
                    temperature=0.78,
                    max_tokens=budget.max_tokens,
                    role=budget.model,
                    owner_scope=f"{internal_id}:proactive-companion",
                )
                try:
                    message = _validate_model_companion_message(
                        str(response or ""), recent_assistant
                    )
                    break
                except ValueError as exc:
                    last_validation_error = exc
            resource_governor.record(
                "proactive_messaging",
                internal_id,
                tokens=max(1, int(len(str(response or "").split()) * 1.33)),
                wall_seconds=time.perf_counter() - generation_started,
                model=budget.model,
                outcome="completed" if message else "invalid_draft",
            )
            if not message:
                raise last_validation_error or ValueError(
                    "Companion model returned no usable draft"
                )
            draft = {
                "id": uuid.uuid4().hex,
                "message": message,
                "topic": _message_topic(message),
                "created_at": now.isoformat(),
                "expires_at": (
                    now + timedelta(hours=self._companion_draft_ttl_hours)
                ).isoformat(),
                "context_signature": _context_signature(generation_user_history),
                "generator": "active_persona_model",
            }
            with self._companion_draft_state_lock:
                latest = UserManager.get_user_profile(internal_id) or profile
                latest_user, latest_assistant = self._companion_context(
                    platform, internal_id
                )
                if draft["context_signature"] and draft[
                    "context_signature"
                ] != _context_signature(latest_user):
                    raise ValueError("Conversation changed while drafting")
                drafts = self._clean_companion_drafts(
                    latest, latest_user, latest_assistant, now
                )
                if not any(
                    SequenceMatcher(
                        None,
                        message.casefold(),
                        str(item.get("message") or "").casefold(),
                    ).ratio()
                    >= 0.74
                    for item in drafts
                ):
                    drafts.append(draft)
                UserManager.update_user_profile(
                    internal_id,
                    {
                        _COMPANION_DRAFT_QUEUE_KEY: drafts[
                            -self._companion_draft_target :
                        ],
                        _COMPANION_DRAFT_ATTEMPT_KEY: {
                            "status": "ready",
                            "last_attempt_at": now.isoformat(),
                            "failure_count": 0,
                            "next_retry_at": None,
                        },
                    },
                )
            logger.info("Prepared a validated companion draft for %s", internal_id)
        except Exception as exc:
            try:
                latest = UserManager.get_user_profile(internal_id) or {}
                attempt = latest.get(_COMPANION_DRAFT_ATTEMPT_KEY) or {}
                failures = min(6, int(attempt.get("failure_count", 0)) + 1)
                retry_minutes = min(360, 15 * (2 ** (failures - 1)))
                UserManager.update_user_profile(
                    internal_id,
                    {
                        _COMPANION_DRAFT_ATTEMPT_KEY: {
                            "status": "retrying",
                            "last_attempt_at": now.isoformat(),
                            "failure_count": failures,
                            "next_retry_at": (
                                now + timedelta(minutes=retry_minutes)
                            ).isoformat(),
                            "last_error": type(exc).__name__,
                        }
                    },
                )
            except Exception:
                pass
            logger.warning("Companion model draft was unavailable: %s", exc)
        finally:
            with self._companion_draft_threads_lock:
                self._companion_draft_threads.pop(internal_id, None)

    def _cleanup_old_contacts(self):
        """
        Clean up old entries from last_contact cache to prevent memory growth.
        Keeps only the most recent MAX_CONTACT_HISTORY entries.
        """
        with self.last_contact_lock:
            if len(self.last_contact) > self.MAX_CONTACT_HISTORY:
                # Sort by timestamp and keep only recent entries
                sorted_contacts = sorted(
                    self.last_contact.items(), key=lambda x: x[1], reverse=True
                )
                self.last_contact = dict(sorted_contacts[: self.MAX_CONTACT_HISTORY])
                logger.info(
                    f"Cleaned up contact history, kept {self.MAX_CONTACT_HISTORY} most recent entries"
                )

    async def _maybe_send_proactive_message(self, user_info: Dict):
        """
        Decide if we should send a proactive message to this user.

        Args:
            user_info: Dict with 'internal_id', 'platform', 'external_user_id', etc.
        """
        internal_id = user_info.get("internal_id")
        if not internal_id:
            return

        # Check user preferences
        user_profile = UserManager.get_user_profile(internal_id) or {}

        # Skip if user has disabled proactive messaging
        opportunity_only = user_profile.get("proactive_opportunity_only") is True
        if not user_profile.get("proactive_messaging_enabled", False):
            return

        # Skip if user is marked as busy
        if user_profile.get("busy", False):
            logger.debug(f"User {internal_id} is busy, skipping proactive message")
            return

        # Quiet and balanced modes wait for a reply. Companion mode is an
        # explicit opt-in to occasional social contact, so silence is not
        # interpreted as rejection; its cadence and delivery caps still apply.
        if (
            user_profile.get("proactive_awaiting_response") is True
            and user_profile.get("proactive_style") != "companion"
            and not opportunity_only
        ):
            logger.debug(
                "User %s has not responded to the previous proactive message; skipping",
                internal_id,
            )
            return

        # Get last conversation time (thread-safe)
        with self.last_contact_lock:
            last_contact_time = self.last_contact.get(internal_id)
        now = datetime.now(timezone.utc)  # Use timezone-aware datetime

        # A generated candidate may still be rejected by a topic-specific
        # cooldown. Persist a separate attempt cadence so the service does not
        # spend model tokens regenerating the same blocked check-in every poll.
        last_generation = user_profile.get("last_proactive_generation_at")
        if isinstance(last_generation, str):
            try:
                last_generation = datetime.fromisoformat(
                    last_generation.replace("Z", "+00:00")
                )
            except ValueError:
                last_generation = None
        if isinstance(last_generation, datetime) and not opportunity_only:
            if last_generation.tzinfo is None:
                last_generation = last_generation.replace(tzinfo=timezone.utc)
            cooldown_hours = max(
                1.0,
                float(
                    user_profile.get(
                        "proactive_generation_cooldown_hours",
                        os.getenv("PROACTIVE_GENERATION_COOLDOWN_HOURS", "4"),
                    )
                ),
            )
            if now - last_generation < timedelta(hours=cooldown_hours):
                return

        allowed, _reason = delivery_allowed(user_profile, "", now)
        if not allowed:
            return

        # Quiet hours and a persisted daily cap prevent Curie from becoming
        # intrusive even when the service restarts.
        try:
            timezone_name = user_profile.get("timezone") or "UTC"
            local_now = now.astimezone(ZoneInfo(timezone_name))
        except (ZoneInfoNotFoundError, TypeError, ValueError):
            local_now = now
        quiet = user_profile.get("proactive_quiet_hours", {"start": 22, "end": 8})
        quiet_start = int(quiet.get("start", 22)) % 24
        quiet_end = int(quiet.get("end", 8)) % 24
        in_quiet_hours = _hour_in_quiet_window(local_now.hour, quiet_start, quiet_end)
        if in_quiet_hours:
            return

        today = local_now.date().isoformat()
        if user_profile.get("proactive_count_date") == today:
            if int(user_profile.get("proactive_count_today", 0)) >= int(
                user_profile.get("proactive_daily_max", 2)
            ):
                return

        for persisted_key in ("last_proactive_at", "last_user_interaction_at"):
            persisted_last = user_profile.get(persisted_key)
            if isinstance(persisted_last, str):
                try:
                    persisted_last = datetime.fromisoformat(
                        persisted_last.replace("Z", "+00:00")
                    )
                except ValueError:
                    persisted_last = None
            if isinstance(persisted_last, datetime):
                if persisted_last.tzinfo is None:
                    persisted_last = persisted_last.replace(tzinfo=timezone.utc)
                if last_contact_time is None or persisted_last > last_contact_time:
                    last_contact_time = persisted_last

        # Get user's preferred check-in interval (in hours)
        min_interval_hours = user_profile.get("proactive_interval_hours", 24)
        try:
            from memory.adaptation import get_adaptation_state

            adaptation = get_adaptation_state(str(internal_id))
            if adaptation["enabled"] and any(
                item.get("setting") == "notification_cadence_hours"
                for item in adaptation["history"]
            ):
                min_interval_hours = adaptation["preferences"][
                    "notification_cadence_hours"
                ]
        except Exception:
            pass
        negative_signals = max(0, int(user_profile.get("proactive_rejection_count", 0)))
        min_interval_hours = float(min_interval_hours) * min(4, 1 + negative_signals)

        # Check if enough time has passed
        if last_contact_time and not opportunity_only:
            hours_since_contact = (now - last_contact_time).total_seconds() / 3600
            if hours_since_contact < min_interval_hours:
                logger.debug(
                    f"Too soon to contact user {internal_id} ({hours_since_contact:.1f}h < {min_interval_hours}h)"
                )
                return

        # Randomly decide whether to send (using class constant)
        if not opportunity_only and random.random() > self.message_probability:
            logger.debug(
                f"Random check skipped proactive message for user {internal_id}"
            )
            return

        platform = user_info.get("platform")
        external_user_id = user_info.get("external_user_id")

        # Generate and send message
        UserManager.update_user_profile(
            internal_id, {"last_proactive_generation_at": now.isoformat()}
        )
        pending_open_source = str(
            user_profile.get("open_source_pending_preview_id") or ""
        )
        pending_autonomy = str(
            user_profile.get("bounded_autonomy_pending_report_id") or ""
        )
        pending_enhancement = str(
            user_profile.get("self_enhancement_pending_report_id") or ""
        )
        message = ""
        open_source_message = False
        if pending_enhancement:
            try:
                if user_profile.get("self_enhancement_enabled") is False:
                    raise LookupError("self-enhancement disabled by user")
                from services.self_enhancement import (
                    get_run_report,
                    render_enhancement_digest,
                    self_enhancement as _se_svc,
                )

                report = get_run_report(str(internal_id), pending_enhancement)
                if report is None:
                    raise LookupError("self-enhancement report not found")
                # Drop stale reports from superseded commits, expired previews, or non-urgent tracking-only scans.
                se_svc = getattr(self, "_self_enhancement", None) or _se_svc
                head_res = se_svc._git("rev-parse", "HEAD")
                current_head = (
                    head_res["output"].strip().splitlines()[-1]
                    if head_res.get("returncode") == 0 and head_res.get("output")
                    else ""
                )
                report_sha = str(report.get("base_sha") or "").strip()
                if current_head and report_sha and report_sha != current_head:
                    raise LookupError("stale self-enhancement report from older commit")
                if report.get("status") == "patch_ready" and report.get("preview_id"):
                    try:
                        se_svc.previews.load(
                            str(internal_id), str(report["preview_id"])
                        )
                    except Exception as prev_exc:
                        raise LookupError(
                            "self-enhancement preview expired"
                        ) from prev_exc
                if report.get("status") == "findings_tracked" and not (
                    int((report.get("by_severity") or {}).get("high", 0))
                    + int((report.get("by_severity") or {}).get("critical", 0))
                ):
                    raise LookupError("non-urgent findings_tracked report skipped")
                if not delivery_allowed(user_profile, "Curie self-enhancement", now)[0]:
                    pending_enhancement = ""
                else:
                    message = render_enhancement_digest(report)
                    self._generation_reasons[str(internal_id)] = (
                        "Continuous self-enhancement prepared a verified fix or detected a high-severity issue."
                    )
                    self._generation_topics[str(internal_id)] = "Curie self-enhancement"
                    self._generation_enhancement_report_ids[str(internal_id)] = (
                        pending_enhancement
                    )
            except Exception:
                UserManager.update_user_profile(
                    internal_id, {"self_enhancement_pending_report_id": ""}
                )
                pending_enhancement = ""
        if not message and pending_autonomy:
            try:
                if user_profile.get("bounded_autonomy_enabled") is False:
                    raise LookupError("bounded autonomy disabled by user")
                from services.bounded_autonomy import (
                    bounded_autonomy as _ba_svc,
                    get_report,
                    render_digest,
                )

                report = get_report(str(internal_id), pending_autonomy)
                if report is None:
                    raise LookupError("bounded-autonomy report not found")
                ba_svc = getattr(self, "_bounded_autonomy", None) or _ba_svc
                head_res = ba_svc._git("rev-parse", "HEAD")
                current_head = (
                    head_res["output"].strip().splitlines()[-1]
                    if head_res.get("returncode") == 0 and head_res.get("output")
                    else ""
                )
                report_sha = str(report.get("base_sha") or "").strip()
                if current_head and report_sha and report_sha != current_head:
                    raise LookupError("stale bounded-autonomy report from older commit")
                if report.get("preview_id"):
                    try:
                        ba_svc.previews.load(
                            str(internal_id), str(report["preview_id"])
                        )
                    except Exception as prev_exc:
                        raise LookupError(
                            "bounded-autonomy preview expired"
                        ) from prev_exc
                if not delivery_allowed(user_profile, "Curie maintenance", now)[0]:
                    pending_autonomy = ""
                else:
                    message = render_digest(report)
                    self._generation_reasons[str(internal_id)] = (
                        "You enabled bounded repository maintenance and this cycle produced an actionable result."
                    )
                    self._generation_topics[str(internal_id)] = "Curie maintenance"
                    self._generation_autonomy_report_ids[str(internal_id)] = (
                        pending_autonomy
                    )
            except Exception:
                UserManager.update_user_profile(
                    internal_id, {"bounded_autonomy_pending_report_id": ""}
                )
                pending_autonomy = ""
        if not message and pending_open_source:
            try:
                if user_profile.get("open_source_contributions_enabled") is False:
                    raise LookupError("open-source contributions disabled by user")
                from services.action_previews import preview_store

                preview = preview_store.load(
                    str(internal_id),
                    pending_open_source,
                    expected_action="github_contribution_publish",
                )
                if not delivery_allowed(user_profile, "open-source contribution", now)[
                    0
                ]:
                    pending_open_source = ""
                else:
                    payload = dict(preview.get("payload") or {})
                    message = (
                        "I found a small open-source contribution that looks worthwhile: "
                        f"**{payload.get('repository', 'a GitHub project')}** — "
                        f"{preview.get('summary', 'a bounded code improvement')}\n\n"
                        "Nothing has been published. To inspect the exact patch and decide, reply "
                        f"`/opensource publish {pending_open_source}`."
                    )
                    self._generation_reasons[str(internal_id)] = (
                        "You enabled proactive open-source contribution discovery."
                    )
                    self._generation_topics[str(internal_id)] = (
                        "open-source contribution"
                    )
                    open_source_message = True
            except Exception:
                UserManager.update_user_profile(
                    internal_id, {"open_source_pending_preview_id": ""}
                )
                pending_open_source = ""
        if not message:
            message = await self._generate_proactive_message(
                internal_id, platform or "legacy"
            )
        if not message.strip():
            self._generation_reasons.pop(str(internal_id), None)
            self._generation_topics.pop(str(internal_id), None)
            self._generation_finding_ids.pop(str(internal_id), None)
            self._generation_autonomy_report_ids.pop(str(internal_id), None)
            self._generation_enhancement_report_ids.pop(str(internal_id), None)
            self._generation_open_loops.pop(str(internal_id), None)
            logger.debug(
                "No eligible proactive message was available for user %s", internal_id
            )
            return
        topic = self._generation_topics.pop(str(internal_id), _message_topic(message))
        finding_id = self._generation_finding_ids.pop(str(internal_id), None)
        autonomy_report_id = self._generation_autonomy_report_ids.pop(
            str(internal_id), None
        )
        enhancement_report_id = self._generation_enhancement_report_ids.pop(
            str(internal_id), None
        )
        sent_open_loop = self._generation_open_loops.pop(str(internal_id), None)
        allowed, _reason = delivery_allowed(user_profile, topic, now)
        if not allowed:
            self._generation_reasons.pop(str(internal_id), None)
            return

        # Send via appropriate connector

        if platform and external_user_id and platform in self.connectors:
            if platform == "telegram" and finding_id:
                from services.research_presentation import compact_research
                from services.autonomous_learning import list_findings

                finding = next(
                    (
                        item
                        for item in list_findings(str(internal_id))
                        if item["id"] == finding_id
                    ),
                    None,
                )
                if finding:
                    # Candidate text is length-limited; preserve full journal URLs.
                    message = (
                        message.split("\n\nSources:", 1)[0]
                        + "\n\nSources:\n"
                        + "\n".join(
                            source["url"]
                            for source in finding.get("sources", [])
                            if source.get("url")
                        )
                    )
                message = compact_research(str(internal_id), message)
            connector = self.connectors[platform]
            success = await self._send_via_connector(
                connector, external_user_id, message
            )

            if success:
                # Update last contact time (thread-safe)
                with self.last_contact_lock:
                    self.last_contact[internal_id] = now
                previous_count = (
                    int(user_profile.get("proactive_count_today", 0))
                    if user_profile.get("proactive_count_date") == today
                    else 0
                )
                safe_reason = self._generation_reasons.pop(
                    str(internal_id),
                    "You opted in and the configured check-in interval elapsed.",
                )
                bandit_category = self._generation_bandit_categories.pop(
                    str(internal_id),
                    _normalize_bandit_category(
                        topic,
                        enhancement=bool(enhancement_report_id),
                        autonomy=bool(autonomy_report_id),
                        open_source=bool(open_source_message),
                        finding=bool(finding_id),
                        open_loop=bool(sent_open_loop),
                    ),
                )
                UserManager.update_user_profile(
                    internal_id,
                    {
                        "last_proactive_at": now,
                        "proactive_last_bandit_context": {
                            "sent_at": now.isoformat(),
                            "hour": local_now.hour,
                            "category": bandit_category,
                            "channel": str(platform or "unknown")[:32],
                            "credited": False,
                        },
                        "proactive_count_date": today,
                        "proactive_count_today": previous_count + 1,
                        **delivery_updates(user_profile, topic, safe_reason, now),
                        **(
                            {"open_source_pending_preview_id": ""}
                            if open_source_message
                            else {}
                        ),
                        **(
                            {"bounded_autonomy_pending_report_id": ""}
                            if autonomy_report_id
                            else {}
                        ),
                        **(
                            {"self_enhancement_pending_report_id": ""}
                            if enhancement_report_id
                            else {}
                        ),
                    },
                )
                try:
                    from services.proactive_bandit import record_proactive_impression

                    record_proactive_impression(
                        str(internal_id),
                        hour=local_now.hour,
                        category=bandit_category,
                        channel=str(platform or "unknown"),
                    )
                except Exception:
                    pass
                # Store it in the same platform session used by normal chat so a
                # reply such as "why did you say that?" has the right context.
                get_session_manager().add_message(
                    platform, internal_id, "assistant", message
                )
                if finding_id:
                    self._autonomous_learning.mark_shared(
                        str(internal_id), finding_id, now
                    )
                if sent_open_loop is not None:
                    try:
                        from services.proactive_loops import mark_open_loop_checked_in

                        mark_open_loop_checked_in(
                            str(internal_id),
                            sent_open_loop[0],
                            sent_open_loop[1],
                            now=now,
                        )
                    except Exception as exc:
                        logger.debug("Open-loop check-in mark skipped: %s", exc)
                logger.info(
                    f"✅ Sent proactive message to user {internal_id} on {platform}"
                )
            else:
                logger.warning(
                    f"Failed to send proactive message to user {internal_id} on {platform}"
                )

    async def _generate_proactive_message(
        self, internal_id: str, platform: str = "legacy"
    ) -> str:
        """
        Generate a natural, caring check-in message.

        Args:
            internal_id: User's internal ID

        Returns:
            Generated message text
        """
        # Load user profile and recent history
        user_profile = UserManager.get_user_profile(internal_id) or {}
        from utils.temporal_context import recent_rows

        opportunity_only = user_profile.get("proactive_opportunity_only") is True

        history_rows = recent_rows(
            get_session_manager().get_history(platform, internal_id)
        )
        history = [(row["role"], row["content"]) for row in history_rows[-10:]]
        candidates = []
        research_candidate = self._autonomous_learning.share_candidate(
            str(internal_id), user_profile
        )
        if research_candidate:
            candidates.append(research_candidate)

        # Refresh a small upcoming Calendar window before ranking suggestions.
        # This remains read-only and only runs for owners who already opted in
        # to proactive messaging and connected Google Calendar.
        calendar_rows: list[dict] = []
        local_hour = datetime.now(timezone.utc).hour
        try:
            from connectors.google_oauth import calendar_list_events
            from services.personal_ops import import_calendar_events

            timezone_name = str(user_profile.get("timezone") or "UTC")
            try:
                local_tz = ZoneInfo(timezone_name)
            except ZoneInfoNotFoundError:
                local_tz = timezone.utc
            calendar_now = datetime.now(local_tz)
            local_hour = calendar_now.hour
            rows = await calendar_list_events(
                str(internal_id),
                time_min=calendar_now.isoformat(),
                time_max=(calendar_now + timedelta(days=7)).isoformat(),
                limit=30,
            )
            if rows:
                calendar_rows = list(rows)
                import_calendar_events(str(internal_id), rows, provider="google")
        except PermissionError:
            pass
        except Exception as exc:
            logger.debug("Proactive calendar refresh unavailable: %s", exc)

        # Open-loop follow-ups & cross-signal awareness (Dot/Muse-style context proactivity).
        try:
            from services.proactive_loops import (
                build_cross_signal_candidates,
                build_open_loop_candidates,
                engagement_weight_for_hour,
                has_outdoor_or_travel_event,
            )

            hour_weight = engagement_weight_for_hour(user_profile, local_hour)
            for loop_candidate in build_open_loop_candidates(
                str(internal_id), user_profile
            ):
                loop_candidate["priority"] = round(
                    float(loop_candidate.get("priority", 0.85)) * hour_weight, 3
                )
                candidates.append(loop_candidate)
            weather_note = str(user_profile.get("last_weather_alert") or "").strip()
            if (
                not weather_note
                and calendar_rows
                and has_outdoor_or_travel_event(calendar_rows)
            ):
                owner_loc = str(user_profile.get("location") or "").strip()
                if owner_loc:
                    try:
                        from utils.weather import get_weather

                        wx = await asyncio.wait_for(
                            get_weather(owner_loc, day_offset=0), timeout=4.0
                        )
                        if isinstance(wx, dict):
                            wx_parts = [
                                str(wx.get("condition") or wx.get("description") or ""),
                                str(wx.get("warning") or wx.get("alert") or ""),
                                str(wx.get("summary") or ""),
                            ]
                            weather_note = " ".join(
                                p.strip() for p in wx_parts if p.strip()
                            )
                    except Exception as exc:
                        logger.debug("Proactive live weather refresh skipped: %s", exc)
            portfolio_note = str(user_profile.get("last_portfolio_alert") or "").strip()
            for signal_candidate in build_cross_signal_candidates(
                str(internal_id),
                user_profile,
                weather_summary=weather_note or None,
                calendar_events=calendar_rows,
                portfolio_note=portfolio_note or None,
            ):
                candidates.append(signal_candidate)
        except Exception as exc:
            logger.debug("Open-loop / cross-signal proactivity skipped: %s", exc)

        try:
            from services.personal_ops import daily_briefing_candidate

            briefing = daily_briefing_candidate(str(internal_id), user_profile)
            if briefing:
                candidates.append(
                    {
                        **briefing,
                        "kind": "deadline",
                        "confidence": 1.0,
                        "urgency": 0.8,
                        "usefulness": 0.95,
                        "priority": 0.9,
                    }
                )
        except Exception as exc:
            logger.debug("Personal agenda briefing unavailable: %s", exc)

        # Add bounded concierge offers only for owners who explicitly enabled
        # them. These prepare or propose; they never perform external actions.
        try:
            from services.proactive_concierge import build_concierge_candidates

            candidates.extend(
                build_concierge_candidates(str(internal_id), user_profile, history)
            )
        except Exception as exc:
            logger.debug("Proactive concierge unavailable: %s", exc)

        # Prefer a grounded, permission-seeking helpful suggestion when the
        # neural predictor has enough evidence. It can propose but never act.
        if (
            user_profile.get("proactive_predictions_enabled", True)
            and user_profile.get("proactive_style", "balanced") != "companion"
            and not opportunity_only
        ):
            try:
                from memory.adaptive import generate_helpful_prediction

                prediction = await asyncio.to_thread(
                    generate_helpful_prediction,
                    internal_id,
                    user_profile,
                    history,
                )
                if prediction and self._prediction_is_grounded(
                    prediction, user_profile, history
                ):
                    candidates.append(
                        {
                            "message": str(prediction["suggestion"]).strip(),
                            "reason": str(prediction["reason"]),
                            "topic": _message_topic(str(prediction["suggestion"])),
                            "kind": "routine",
                            "confidence": prediction.get("confidence", 0),
                            "urgency": 0.25,
                            "usefulness": 0.7,
                            "priority": 0.6,
                        }
                    )
            except Exception as exc:
                logger.debug("Proactive prediction unavailable: %s", exc)

        companion_mode = user_profile.get("proactive_style") == "companion"
        if companion_mode and not opportunity_only:
            conversational = await self._generate_conversational_candidate(
                internal_id, user_profile, history
            )
            if conversational:
                candidates.append(conversational)

        recent_assistant = {
            message.strip()
            for role, message in history
            if role == "assistant" and message.strip()
        }
        recent_topics = list(
            (user_profile.get("proactive_topic_last_sent") or {}).keys()
        )[-3:]
        if not companion_mode and not opportunity_only:
            fallback_topic, fallback = next(
                (
                    (topic, message)
                    for topic, message in _CONVERSATIONAL_FALLBACKS
                    if topic not in recent_topics and message not in recent_assistant
                ),
                _CONVERSATIONAL_FALLBACKS[
                    len(history) % len(_CONVERSATIONAL_FALLBACKS)
                ],
            )
            candidates.append(
                {
                    "message": fallback,
                    "reason": "You opted in and the configured check-in interval elapsed.",
                    "topic": fallback_topic,
                    "kind": "check_in",
                    "confidence": 1.0,
                    "urgency": 0,
                    "usefulness": 0.35,
                    "priority": 0.3,
                }
            )
        if not candidates:
            return ""
        from services.proactive_policy import rank_candidates

        if opportunity_only:
            # A clock tick is not a reason to contact the user. Require an
            # actual sourced discovery, agenda item, or conversation follow-up.
            candidates = [
                candidate
                for candidate in candidates
                if candidate.get("evidence") or candidate.get("kind") == "deadline"
            ]
        try:
            from services.proactive_bandit import proactive_affinity_score

            try:
                tz_obj = ZoneInfo(str(user_profile.get("timezone") or "UTC"))
                now_hour = datetime.now(timezone.utc).astimezone(tz_obj).hour
            except Exception:
                now_hour = datetime.now(timezone.utc).hour
            for cand in candidates:
                mult = proactive_affinity_score(
                    str(internal_id),
                    hour=now_hour,
                    category=str(cand.get("kind") or "check_in"),
                    channel=str(platform or ""),
                )
                if mult != 1.0:
                    cand["priority"] = round(
                        min(1.0, float(cand.get("priority", 0.5)) * mult), 3
                    )
        except Exception:
            pass
        ranked = rank_candidates(candidates, user_profile)
        if opportunity_only:
            ranked = [
                candidate
                for candidate in ranked
                if delivery_allowed(user_profile, candidate["topic"])[0]
                and candidate["message"].strip() not in recent_assistant
            ]
        if not ranked:
            return ""
        selected = ranked[0]
        self._generation_reasons[str(internal_id)] = str(selected["reason"])[:180]
        self._generation_topics[str(internal_id)] = str(
            selected.get("topic") or "general check-in"
        )[:80]
        self._generation_bandit_categories[str(internal_id)] = str(
            selected.get("kind") or "check_in"
        )[:40]
        if (
            research_candidate
            and selected.get("topic") == research_candidate.get("topic")
            and research_candidate.get("finding_id")
        ):
            self._generation_finding_ids[str(internal_id)] = str(
                research_candidate["finding_id"]
            )
        else:
            self._generation_finding_ids.pop(str(internal_id), None)
        if (
            selected.get("kind") == "open_loop"
            and selected.get("thread_id")
            and selected.get("open_loop")
        ):
            self._generation_open_loops[str(internal_id)] = (
                str(selected["thread_id"]),
                str(selected["open_loop"]),
            )
        else:
            self._generation_open_loops.pop(str(internal_id), None)
        selected_message = str(selected["message"])
        if selected.get("kind") in {
            "open_loop",
            "cross_signal_weather",
            "cross_signal_portfolio",
        }:
            try:
                from services.proactive_loops import naturalize_proactive_candidate

                selected_message = await asyncio.to_thread(
                    naturalize_proactive_candidate, selected, user_profile
                )
            except Exception as exc:
                logger.debug("Proactive candidate naturalization skipped: %s", exc)
        logger.info(
            "Selected proactive candidate for %s: %s",
            internal_id,
            selected["ranking_reason"],
        )
        return selected_message

    async def _generate_conversational_candidate(
        self, internal_id: str, profile: dict, history: list[tuple[str, str]]
    ) -> dict | None:
        """Prefer a validated persona draft; deterministic text is last-resort."""
        raw_user_history = [
            str(message).strip() for role, message in history if role == "user"
        ][-6:]
        user_history = _thematic_user_history(raw_user_history)
        recent_assistant = [
            str(message).strip() for role, message in history if role == "assistant"
        ][-6:]
        selected = self._pop_companion_draft(
            internal_id, profile, user_history, recent_assistant
        )
        if selected is not None:
            topic, candidate = selected
            return {
                "message": candidate,
                "reason": (
                    "Curie's active personality model prepared this private companion "
                    "message asynchronously and it passed grounding, tone, repetition, "
                    "and safety checks."
                ),
                "topic": topic,
                "kind": "check_in",
                "confidence": 0.95,
                "urgency": 0.1,
                "usefulness": 0.5,
                "priority": 0.62,
            }
        selected = _grounded_companion_followup(user_history, recent_assistant)
        contextual = selected is not None
        if selected is None:
            selected = _companion_fallback(profile, recent_assistant)
        if selected is None:
            return None
        topic, candidate = selected
        return {
            "message": candidate,
            "reason": (
                f"Companion mode matched an explicit recent {topic} topic."
                if contextual
                else "You explicitly enabled companion mode for occasional caring check-ins."
            ),
            "topic": topic,
            "kind": "routine" if contextual else "check_in",
            "confidence": 0.9 if contextual else 1.0,
            "urgency": 0.1,
            "usefulness": 0.55 if contextual else 0.4,
            "priority": 0.55,
        }

    @staticmethod
    def _prediction_is_grounded(
        prediction: dict, profile: dict, history: list[tuple[str, str]]
    ) -> bool:
        suggestion = str(prediction.get("suggestion", "")).strip()
        from agent.tooling.weather_tool import _requested_range
        from utils.temporal_context import local_now

        try:
            dates = _requested_range(suggestion, local_now(profile).date())
            if dates and dates[1] < local_now(profile).date():
                return False
        except ValueError:
            return False
        reason = str(prediction.get("reason", "")).strip()
        if (
            not suggestion.endswith("?")
            or not reason
            or _SENSORY_CLAIM.search(suggestion)
        ):
            return False
        try:
            from memory.adaptive import is_safe_proposed_action

            if not is_safe_proposed_action(suggestion):
                return False
        except Exception:
            return False
        avoided = {
            str(topic).casefold() for topic in profile.get("proactive_avoid_topics", [])
        }
        candidate_text = f"{suggestion} {reason}".casefold()
        if any(topic and topic in candidate_text for topic in avoided):
            return False
        evidence = " ".join(
            str(message) for role, message in history if role == "user"
        ).casefold()
        evidence += (
            " "
            + " ".join(
                str(value)
                for key, value in profile.items()
                if key in {"interests", "projects", "routines", "reminders_preference"}
            ).casefold()
        )
        evidence_words = set(_WORD.findall(evidence)) - _STOPWORDS
        reason_words = set(_WORD.findall(reason.casefold())) - _STOPWORDS
        shared = evidence_words & reason_words
        if not shared:
            return False
        # The predictor must identify at least two observations, or point to an
        # explicit recurring routine. One coincidental keyword is insufficient.
        evidence_count = int(prediction.get("evidence_count", 0) or 0)
        recurring = bool(
            re.search(
                r"\b(?:every|daily|weekly|usually|routine|often)\b", evidence, re.I
            )
        )
        matching_messages = sum(
            bool(set(_WORD.findall(str(message).casefold())) & reason_words)
            for role, message in history
            if role == "user"
        )
        return evidence_count >= 2 and (matching_messages >= 2 or recurring)

    async def _send_via_connector(
        self, connector, external_user_id: str, message: str
    ) -> bool:
        """
        Send message via the appropriate connector.

        Args:
            connector: The connector instance
            external_user_id: Platform-specific user ID
            message: Message to send

        Returns:
            True if successful, False otherwise
        """
        try:
            # Different connectors may have different outbound message interfaces.
            # We support a small set of duck-typed options here so proactive sends
            # can work even if a connector doesn't expose `send_message` directly.

            async def _call_maybe_async(func, *args, **kwargs):
                """Call `func` which may be sync or async, invoking it exactly once."""
                if inspect.iscoroutinefunction(func) or inspect.iscoroutinefunction(
                    getattr(func, "__call__", None)
                ):
                    return await func(*args, **kwargs)
                result = await asyncio.to_thread(func, *args, **kwargs)
                if inspect.isawaitable(result):
                    return await result
                return result

            # 1. Preferred interface: `send_message(external_user_id, message)`
            if hasattr(connector, "send_message"):
                result = await _call_maybe_async(
                    connector.send_message, external_user_id, message
                )
                return result is not False

            # 2. Common generic interfaces on some connectors: `send` or `send_text`
            if hasattr(connector, "send"):
                result = await _call_maybe_async(
                    connector.send, external_user_id, message
                )
                return result is not False

            if hasattr(connector, "send_text"):
                result = await _call_maybe_async(
                    connector.send_text, external_user_id, message
                )
                return result is not False

            # 3. Fallback: treat the connector itself as a callable sender.
            if callable(connector):
                result = await _call_maybe_async(connector, external_user_id, message)
                return result is not False

            # If we reach here, we don't know how to send via this connector.
            logger.warning(
                "Connector %s does not implement a supported outbound messaging interface "
                "(expected one of: send_message, send, send_text, or a callable).",
                type(connector).__name__,
            )
            return False
        except Exception as e:
            logger.error(f"Error sending message via connector: {e}", exc_info=True)
            return False
