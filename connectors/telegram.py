# connectors/telegram.py
"""
Telegram connector - transport-only concerns.
Receives Telegram events, normalizes to standard format, calls ChatWorkflow.
"""

from utils.instance_paths import assistant_state_dir

import asyncio
from contextlib import suppress
import datetime
import os
import logging
import re
import secrets
import hashlib
from dataclasses import dataclass
from pathlib import Path
import tempfile
import threading
import time
from typing import Optional
from dotenv import load_dotenv

from telegram import Bot, BotCommand, Update
from telegram.error import BadRequest
from telegram.ext import (
    ApplicationBuilder,
    MessageHandler,
    CommandHandler,
    filters,
    ContextTypes,
)
from agent.chat_workflow import ChatWorkflow
from agent.presentation import message as presentation_message

from utils.session import set_busy_temporarily, clear_user_busy
from utils.formatting import professional_message_layout, strip_markdown, telegram_html
from memory import UserManager
from memory.session_store import get_session_manager
from utils.db import is_master_user

load_dotenv()
logger = logging.getLogger(__name__)


@dataclass
class TelegramRuntime:
    workflow: Optional[ChatWorkflow] = None
    application: object = None
    loop: Optional[asyncio.AbstractEventLoop] = None

    @property
    def ready(self) -> bool:
        return self.application is not None and bool(
            getattr(self.application, "running", False)
        )


_runtime = TelegramRuntime()
user_session_map = {}


@dataclass
class PendingAttachment:
    path: str
    kind: str
    filename: str
    created_at: float


_pending_attachments: dict[int, PendingAttachment] = {}
_pending_lock = threading.Lock()
_ATTACHMENT_TTL_SECONDS = 900
_TYPING_ACTION = "typing"
_STARTUP_NOTIFICATION_LOCK = threading.Lock()

# Telegram's ``filters.COMMAND`` excludes slash commands from the generic text
# handler. Keep every workflow-owned command registered here so it remains
# reachable instead of being silently discarded by the transport.
WORKFLOW_COMMANDS = (
    "sources",
    "agenda",
    "birthday",
    "task",
    "audit",
    "privacy",
    "security",
    "health",
    "diagnostics",
    "selfheal",
    "recovery",
    "readiness",
    "capabilities",
    "proactive",
    "adaptation",
    "home",
    "gmail",
    "x",
    "twitter",
    "browser",
    "memory",
    "skill",
    "approve",
    "reject",
    "reset_preferences",
    "status",
    "metrics",
    "tasks",
    "doctor",
    "logs",
    "stop",
    "restart",
    "enhance",
    "aiscout",
    "market",
    "options",
    "autonomy",
    "autolearn",
    "opensource",
    "xresearch",
    "research",
    "budgets",
    "learning",
    "new",
    "calendar",
    "flight",
    "track",
    "places",
    "maps",
    "dashboard",
    "telemetry",
    "analytics",
    "observatory",
    "organize",
    "note",
    "channel",
    "cron",
    "service",
    "auth",
    "curie",
)

# Keep the picker focused on everyday actions. Advanced commands remain registered
# and discoverable in /help; hiding them must never disable recovery or privacy.
COMMAND_MENU = (
    ("help", "Show everyday commands and advanced controls"),
    ("agenda", "Show your upcoming agenda"),
    ("reminders", "List upcoming reminders"),
    ("task", "List or manage multi-step tasks"),
    ("sources", "Show sources for a recent update"),
    ("remember", "Save a preference or fact"),
    ("voice", "Voice replies: on, off, status, or help"),
    ("proactive", "Manage proactive updates and quiet time"),
    ("busy", "Pause proactive messages temporarily"),
    ("resume", "Resume proactive messages"),
    ("health", "Check capability readiness"),
    ("reset", "Start a fresh conversation"),
)

COMMAND_HELP_GROUPS = (
    ("Everyday", tuple(command for command, _ in COMMAND_MENU)),
    (
        "Voice tuning (details: /voice help)",
        (
            "voice_profile",
            "voice_accent",
            "voice_speed",
            "voice_warmth",
            "voice_expression",
            "voice_sample",
            "voice_custom",
            "voice_help",
        ),
    ),
    (
        "Preferences and privacy",
        (
            "adaptation",
            "memory",
            "reset_preferences",
            "privacy",
            "audit",
            "security",
            "clear_memory",
        ),
    ),
    (
        "Connections and extras",
        (
            "birthday",
            "poll",
            "home",
            "gmail",
            "x",
            "twitter",
            "browser",
            "skill",
            "calendar",
            "flight",
            "track",
            "places",
            "maps",
            "dashboard",
            "telemetry",
            "analytics",
            "observatory",
            "organize",
            "note",
            "research",
            "xresearch",
            "aiscout",
            "market",
            "options",
            "autolearn",
            "learning",
        ),
    ),
    (
        "Approvals and recovery (existing permission checks still apply)",
        (
            "approve",
            "reject",
            "enhance",
            "autonomy",
            "opensource",
            "budgets",
            "diagnostics",
            "selfheal",
            "recovery",
            "readiness",
            "capabilities",
            "status",
            "metrics",
            "tasks",
            "doctor",
            "logs",
            "channel",
            "cron",
            "service",
            "auth",
            "curie",
            "stop",
            "restart",
        ),
    ),
    ("Setup and session details", ("start", "whoami", "identify", "history", "new")),
)


async def handle_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Static, token-free help also works when the conversational engine is down."""
    if not update.message:
        return
    if " ".join(getattr(context, "args", []) or []).strip().casefold() == "voice":
        await handle_voice_help(update, context)
        return
    sections = [
        "You can talk to me normally. Commands are shortcuts when you need them."
    ]
    for title, commands in COMMAND_HELP_GROUPS:
        if title == "Everyday":
            body = "\n".join(
                f"/{name} — {description}" for name, description in COMMAND_MENU
            )
        else:
            body = " · ".join(f"/{name}" for name in commands)
        sections.append(f"{title}\n{body}")
    sections.append(
        "/reset clears this chat's history; it does not erase saved preferences. "
        "/clear_memory is an owner-only conversation-history control, "
        "not a complete personal-data erasure."
    )
    await update.message.reply_text("\n\n".join(sections))


async def handle_unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message:
        command = (getattr(update.message, "text", None) or "").split(maxsplit=1)
        if command and "@" in command[0]:
            recipient = command[0].split("@", 1)[1].casefold()
            if recipient != str(context.bot.username or "").casefold():
                return  # A group command addressed to a different bot.
        await update.message.reply_text(
            "I don’t recognize that command. Use /help to see the available shortcuts."
        )


def set_workflow(workflow: ChatWorkflow):
    """Set the shared ChatWorkflow instance (called from main.py)."""
    _runtime.workflow = workflow


def is_ready() -> bool:
    return _runtime.ready


async def _shutdown_telegram_runtime() -> None:
    """Stop intake and close event-loop-owned workers before polling exits."""
    application = _runtime.application
    if application is None:
        return
    updater = getattr(application, "updater", None)
    if updater is not None and getattr(updater, "running", False):
        await updater.stop()

    from llm.inference_service import close_inference_service

    await close_inference_service()
    if getattr(application, "running", False):
        await application.stop()


def stop_telegram_bot(timeout: float = 5.0) -> None:
    """Request graceful shutdown from the polling loop's owning thread."""
    loop = _runtime.loop
    if loop is None or not loop.is_running():
        return
    finished = threading.Event()

    async def shutdown_then_stop() -> None:
        try:
            await _shutdown_telegram_runtime()
        except Exception:
            logger.exception("Telegram graceful shutdown failed")
        finally:
            finished.set()
            loop.stop()

    loop.call_soon_threadsafe(lambda: asyncio.create_task(shutdown_then_stop()))
    if not finished.wait(max(0.1, timeout)):
        logger.warning("Telegram graceful shutdown timed out; stopping its event loop")
        loop.call_soon_threadsafe(loop.stop)


async def send_message(
    external_user_id: str,
    message: str,
    parse_mode: Optional[str] = None,
) -> bool:
    """
    Send a proactive message to a Telegram user by their Telegram user ID.

    Used by ProactiveMessagingService to deliver due reminders and check-ins.
    Returns True if the message was sent successfully, False otherwise.

    With no explicit mode, Curie's portable Markdown is polished and converted
    to safe Telegram HTML. Explicit modes are passed through unchanged because
    their callers own escaping and may already provide native markup.
    """
    if _runtime.application is None:
        logger.warning("Telegram app not initialized; cannot send proactive message")
        return False

    outbound_message = (
        professional_message_layout(message) if parse_mode is None else message
    )

    async def deliver(bot) -> None:
        chunks = (
            [outbound_message]
            if parse_mode
            else split_telegram_message(outbound_message)
        )
        for chunk in chunks:
            rendered = chunk if parse_mode else telegram_html(chunk)
            if not parse_mode and len(rendered) > 4096:
                for sub in split_telegram_message(
                    chunk, limit=1800, preferred_limit=1200
                ):
                    await _send_single_chunk(bot, int(external_user_id), sub, None)
                continue
            await _send_single_chunk(bot, int(external_user_id), chunk, parse_mode)

    async def _send_single_chunk(
        bot, chat_id: int, raw_chunk: str, mode: Optional[str]
    ) -> None:
        rendered = raw_chunk if mode else telegram_html(raw_chunk)
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=rendered,
                parse_mode=mode or "HTML",
                disable_web_page_preview=True,
            )
        except BadRequest as exc:
            err = str(exc).lower()
            if "parse entities" in err or "message is too long" in err:
                plain = strip_markdown(raw_chunk)
                for piece in split_telegram_message(
                    plain, limit=3800, preferred_limit=3800
                ):
                    await bot.send_message(
                        chat_id=chat_id,
                        text=piece,
                        disable_web_page_preview=True,
                    )
            else:
                raise

    try:
        current_loop = asyncio.get_running_loop()
        target_loop = _runtime.loop
        if target_loop and target_loop.is_running() and target_loop is not current_loop:
            # The Application bot's HTTP client belongs to the polling loop.
            # A separate short-lived bot keeps proactive delivery entirely on
            # the caller's loop instead of closing the polling transport.
            async with Bot(token=os.environ["TELEGRAM_BOT_TOKEN"]) as outbound_bot:
                await deliver(outbound_bot)
        else:
            await deliver(_runtime.application.bot)
        return True
    except Exception as exc:
        logger.error(
            "Failed to send Telegram proactive message to %s: %s",
            external_user_id,
            exc,
        )
        return False


def get_internal_id(
    tg_user_id: int, telegram_username: str, platform: str = "telegram"
) -> str:
    """
    Get internal user ID for this Telegram user.
    """
    if tg_user_id in user_session_map:
        return user_session_map[tg_user_id]

    return UserManager.get_or_create_user_internal_id(
        channel=platform,
        external_id=tg_user_id,
        secret_username=f"{platform}_{tg_user_id}",
        updated_by="telegram_bot",
    )


async def handle_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _runtime.workflow:
        await update.message.reply_text(presentation_message("unavailable"))
        return

    user = update.effective_user
    if user:
        get_internal_id(user.id, user.username or f"telegram_{user.id}")
    greeting = _runtime.workflow.persona.get("greeting", "Hello!")
    await update.message.reply_text(f"{greeting}")


async def handle_poll(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Create a Telegram poll from `/poll Question | Option 1 | Option 2`."""
    if not update.message:
        return
    raw = " ".join(context.args or []).strip()
    parts = [part.strip() for part in raw.split("|") if part.strip()]
    if len(parts) < 3:
        await update.message.reply_text(
            "Use `/poll Question | Option 1 | Option 2` (up to 10 options).",
            parse_mode="Markdown",
        )
        return
    question, options = parts[0], parts[1:]
    if (
        len(question) > 300
        or len(options) > 10
        or any(len(option) > 100 for option in options)
    ):
        await update.message.reply_text(
            "Polls support a 300-character question and 2 to 10 options of up to 100 characters each."
        )
        return
    await update.message.reply_poll(question=question, options=options)


async def handle_telegram_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    """Keep transient Telegram transport failures concise while retaining retries."""
    error = getattr(context, "error", None)
    error_types = {base.__name__ for base in type(error).__mro__} if error else set()
    if error_types & {"NetworkError", "TimedOut", "RetryAfter"}:
        logger.warning(
            "Transient Telegram network error; polling will retry: %s", error
        )
        return
    logger.error(
        "Unhandled Telegram update error: %s", error, exc_info=error if error else True
    )


def _persona_startup_message() -> str:
    """Choose an awake message belonging to the active personality."""
    persona = getattr(_runtime.workflow, "persona", {}) or {}
    configured = persona.get("startup_messages", [])
    choices = [str(item).strip() for item in configured if str(item).strip()]
    if choices:
        variant = os.getenv("CURIE_STARTUP_VARIANT", "").strip()
        if variant.isdigit():
            return choices[int(variant) % len(choices)]
        return secrets.choice(choices)
    name = str(persona.get("name") or os.getenv("ASSISTANT_NAME") or "Assistant")
    return f"{name} is awake, online, and ready."


def _startup_notification_path() -> Path:
    configured = os.getenv("CURIE_STARTUP_NOTIFICATION_STATE", "").strip()
    return (
        Path(configured)
        if configured
        else assistant_state_dir() / "telegram-startup-notified"
    )


def _startup_notification_due() -> bool:
    try:
        cooldown = max(
            0, int(os.getenv("CURIE_STARTUP_NOTIFICATION_COOLDOWN_SECONDS", "21600"))
        )
    except ValueError:
        cooldown = 0
    if cooldown == 0:
        return True
    path = _startup_notification_path()
    with _STARTUP_NOTIFICATION_LOCK:
        try:
            return not path.exists() or time.time() - path.stat().st_mtime >= cooldown
        except OSError:
            return True


def _mark_startup_notification_sent() -> None:
    try:
        cooldown = int(
            os.getenv("CURIE_STARTUP_NOTIFICATION_COOLDOWN_SECONDS", "21600")
        )
    except ValueError:
        cooldown = 0
    if cooldown <= 0:
        return
    path = _startup_notification_path()
    try:
        with _STARTUP_NOTIFICATION_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.touch()
            path.chmod(0o600)
    except OSError as exc:
        logger.warning("Could not persist startup notification cooldown: %s", exc)


async def handle_whoami(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show IDs needed for an owner to configure MASTER_USER_ID safely."""
    user = update.effective_user
    if not user or not update.message:
        return
    internal_id = get_internal_id(user.id, user.username or f"telegram_{user.id}")
    assistant_name = str(
        getattr(_runtime.workflow, "persona", {}).get("name", "Assistant")
    )
    await update.message.reply_text(
        f"Your {assistant_name} internal ID is:\n"
        f"`{internal_id}`\n\nSet this as `MASTER_USER_ID` in `.env`, then restart Curie.",
        parse_mode="Markdown",
    )


async def notify_master_awake(application) -> None:
    """Send one readiness notification after Telegram initialization succeeds."""
    _runtime.loop = asyncio.get_running_loop()
    set_commands = getattr(application.bot, "set_my_commands", None)
    if set_commands:
        await set_commands(
            [BotCommand(name, description) for name, description in COMMAND_MENU]
        )
    if os.getenv("NOTIFY_MASTER_ON_STARTUP", "true").lower() not in {
        "1",
        "true",
        "yes",
    }:
        return
    master_id = os.getenv("MASTER_USER_ID", "").strip()
    if not master_id:
        logger.info("Startup notification skipped: MASTER_USER_ID is not configured")
        return
    if not _startup_notification_due():
        logger.info("Startup notification skipped during the restart cooldown")
        return
    external_id = UserManager.get_external_id(master_id, "telegram")
    if not external_id:
        logger.warning(
            "Startup notification skipped: master %s has no stored Telegram mapping",
            master_id,
        )
        return
    try:
        await application.bot.send_message(
            chat_id=int(external_id),
            text=_persona_startup_message(),
        )
    except Exception as exc:
        # Telegram forbids a bot from initiating the first private chat. Keep
        # polling alive and tell the operator exactly how to establish consent.
        logger.warning(
            "Could not notify the master at startup: %s. The master must send "
            "/start to this bot once before it can initiate messages.",
            exc,
        )
        return
    _mark_startup_notification_sent()
    logger.info("Sent startup-ready notification to the configured master user")


_TELEGRAM_PROTECTED = re.compile(
    r"```[\s\S]*?```|`[^`\n]+`|\[[^\]\n]+\]\([^\s)]+\)|https?://[^\s<>]+", re.I
)


def _protected_split_ranges(text: str, hard_limit: int) -> list[tuple[int, int]]:
    """Return markup spans that fit in one Telegram message and must stay whole."""
    return [
        (match.start(), match.end())
        for match in _TELEGRAM_PROTECTED.finditer(text)
        if match.end() - match.start() <= hard_limit
    ]


def _safe_telegram_split(text: str, target: int, hard_limit: int) -> int:
    window = text[: min(len(text), target + 1)]
    candidates = [
        window.rfind("\n\n"),
        window.rfind("\n"),
        window.rfind(". "),
        window.rfind("? "),
        window.rfind("! "),
        window.rfind(" "),
    ]
    split_at = next((point for point in candidates if point >= target // 2), -1)
    if split_at < target // 2:
        split_at = min(target, hard_limit)
    elif window[split_at : split_at + 2] in {". ", "? ", "! "}:
        split_at += 1

    for start, end in _protected_split_ranges(text[:hard_limit], hard_limit):
        if start < split_at < end:
            if start >= max(1, target // 3):
                split_at = start
            elif end <= hard_limit:
                split_at = end
            break
    return max(1, min(split_at, hard_limit))


def split_telegram_message(
    text: str, limit: int = 3500, preferred_limit: int = 1400
) -> list[str]:
    """Split at natural boundaries without cutting URLs or Markdown code."""
    text = (text or "").strip()
    if not text:
        return [""]
    limit = max(64, int(limit))
    chunks: list[str] = []
    remaining = text
    target_limit = min(limit, max(400, preferred_limit))
    while len(remaining) > target_limit:
        split_at = _safe_telegram_split(remaining, target_limit, limit)
        chunks.append(remaining[:split_at].strip())
        remaining = remaining[split_at:].strip()
    if remaining:
        chunks.append(remaining)
    return chunks


async def reply_in_chunks(
    message, text: str, parse_mode: Optional[str] = "HTML"
) -> None:
    """Send readable rich-text chunks and safely fall back to plain text."""
    polished = professional_message_layout(text)
    pending = split_telegram_message(polished)
    for raw_chunk in pending:
        sub_chunks = [raw_chunk]
        if parse_mode == "HTML" and len(telegram_html(raw_chunk)) > 4096:
            sub_chunks = split_telegram_message(
                raw_chunk, limit=1800, preferred_limit=1200
            )
        for sub in sub_chunks:
            chunk = telegram_html(sub) if parse_mode == "HTML" else sub
            try:
                await message.reply_text(
                    chunk, parse_mode=parse_mode, disable_web_page_preview=True
                )
            except BadRequest as exc:
                err = str(exc).lower()
                if not parse_mode or (
                    "parse entities" not in err and "message is too long" not in err
                ):
                    raise
                logger.debug("Telegram formatting failed; retrying chunk as plain text")
                for piece in split_telegram_message(
                    strip_markdown(sub), limit=3800, preferred_limit=3800
                ):
                    await message.reply_text(piece)


async def reply_with_result(message, result: dict, fallback: str) -> None:
    """Deliver deliberately separated response parts as distinct messages."""
    parts = [
        str(part).strip()
        for part in result.get("message_parts", [])
        if str(part).strip()
    ]
    if len(parts) > 1:
        for part in parts:
            await reply_in_chunks(message, part)
        return
    await reply_in_chunks(message, result.get("text", fallback))


async def _typing_heartbeat(message) -> None:
    """Keep Telegram's typing indicator alive during slower local inference."""
    try:
        while True:
            await message.get_bot().send_chat_action(
                chat_id=message.chat_id, action=_TYPING_ACTION
            )
            await asyncio.sleep(4)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.debug("Could not refresh Telegram typing indicator: %s", exc)


async def handle_busy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.from_user:
        return
    tg_user_id = update.message.from_user.id
    username = update.message.from_user.username or f"telegram_{tg_user_id}"
    internal_id = get_internal_id(tg_user_id, username)
    set_busy_temporarily(tg_user_id, internal_id=internal_id)
    await update.message.reply_text(
        "D'accord! I'll let you focus for a while. I'll check in again later, mon ami."
    )


async def handle_resume(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.from_user:
        return
    tg_user_id = update.message.from_user.id
    username = update.message.from_user.username or f"telegram_{tg_user_id}"
    internal_id = get_internal_id(tg_user_id, username)
    clear_user_busy(tg_user_id, internal_id=internal_id)
    await update.message.reply_text(presentation_message("resumed"))


async def handle_voice_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Route /voice through the shared preference service and always answer in text."""
    if not update.message or not update.effective_user:
        return
    argument = " ".join(getattr(context, "args", []) or []).strip()
    if argument.casefold() == "help":
        await handle_voice_help(update, context)
        return
    user = update.effective_user
    internal_id = get_internal_id(user.id, user.username or f"telegram_{user.id}")
    command = f"/voice {argument}".strip()
    from memory.adaptation import handle_adaptation_command
    from services.voice_commands import voice_status

    response = (
        voice_status(internal_id, "telegram")
        if argument.casefold() == "status"
        else handle_adaptation_command(internal_id, command, "telegram")
    )
    await update.message.reply_text(
        response or "Use /voice on, /voice off, /voice status, or /voice help."
    )


async def handle_voice_setting_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    """Persist one validated voice profile control."""
    if not update.message or not update.effective_user:
        return
    user = update.effective_user
    internal_id = get_internal_id(user.id, user.username or f"telegram_{user.id}")
    command = update.message.text.split()[0].split("@")[0].removeprefix("/voice_")
    value = " ".join(getattr(context, "args", []) or []).strip()
    from services.voice_commands import configure_voice

    try:
        response = configure_voice(internal_id, command, value)
    except (KeyError, ValueError) as exc:
        response = str(exc)
    await update.message.reply_text(response)


async def handle_voice_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from services.voice_commands import VOICE_HELP

    await update.message.reply_text(VOICE_HELP)


async def handle_voice_sample(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Synthesize a one-shot sample without changing reply modality."""
    if not update.message or not update.effective_user or not _runtime.workflow:
        return
    user = update.effective_user
    internal_id = get_internal_id(user.id, user.username or f"telegram_{user.id}")
    from services.voice_commands import VOICE_SAMPLE_TEXT
    from services.voice_delivery import synthesize_reply

    sample_text = (
        " ".join(getattr(context, "args", []) or []).strip() or VOICE_SAMPLE_TEXT
    )
    sample_text = sample_text[:500]
    path = await synthesize_reply(sample_text, _runtime.workflow.persona, internal_id)
    if not path:
        await update.message.reply_text(
            "The selected voice is not ready. Use /voice status for details."
        )
        return
    try:
        with open(path, "rb") as audio:
            await update.message.reply_voice(voice=audio, caption="Curie voice sample")
    finally:
        Path(path).unlink(missing_ok=True)


async def handle_voice_custom(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Manage explicit consent and owner-scoped reference enrollment."""
    if not update.message or not update.effective_user:
        return
    user = update.effective_user
    internal_id = get_internal_id(user.id, user.username or f"telegram_{user.id}")
    action = " ".join(getattr(context, "args", []) or []).strip().casefold() or "status"
    from services.voice_commands import custom_voice_command

    if action != "enroll":
        await update.message.reply_text(custom_voice_command(internal_id, action))
        return
    from memory.adaptation import get_preferences, set_custom_voice_reference

    preferences = get_preferences(internal_id)
    if not preferences.get("custom_voice_consent"):
        await update.message.reply_text("Use /voice_custom consent before enrollment.")
        return
    replied = getattr(update.message, "reply_to_message", None)
    voice = getattr(replied, "voice", None) if replied else None
    if not voice:
        await update.message.reply_text(
            "Reply to a consenting speaker’s voice note with /voice_custom enroll."
        )
        return
    owner_hash = hashlib.sha256(str(internal_id).encode()).hexdigest()[:16]
    directory = Path("models/voices/custom") / owner_hash
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    source = directory / "reference.ogg"
    target = directory / "reference.wav"
    telegram_file = await voice.get_file()
    await telegram_file.download_to_drive(str(source))
    from utils.voice import get_ffmpeg_executable

    ffmpeg = get_ffmpeg_executable()
    process = await asyncio.create_subprocess_exec(
        ffmpeg,
        "-y",
        "-loglevel",
        "error",
        "-i",
        str(source),
        "-ar",
        "24000",
        "-ac",
        "1",
        str(target),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, error = await process.communicate()
    source.unlink(missing_ok=True)
    if process.returncode or not target.is_file():
        target.unlink(missing_ok=True)
        logger.warning(
            "Custom voice enrollment conversion failed: %s",
            error.decode(errors="replace"),
        )
        await update.message.reply_text("I could not prepare that reference recording.")
        return
    target.chmod(0o600)
    set_custom_voice_reference(internal_id, str(target.resolve()))
    await update.message.reply_text(
        "Reference stored locally. Custom synthesis will become available when the local XTTS model is installed."
    )


async def handle_remember(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Explicit remember command: /remember <key> <value>
    Example: /remember favorite_food pizza
    """
    if not update.message or not update.message.from_user:
        return
    tg_user_id = update.message.from_user.id
    args = context.args if hasattr(context, "args") else []

    if len(args) < 2:
        await update.message.reply_text(
            "Usage: /remember <key> <value>\nExample: /remember favorite_food pizza"
        )
        return

    key = args[0].strip()
    from memory.learning import _PROTECTED_KEYS

    if (
        not key
        or "." in key
        or key.startswith("$")
        or key.casefold() in _PROTECTED_KEYS
    ):
        await update.message.reply_text("❌ That profile key cannot be modified here.")
        return
    value = " ".join(args[1:])

    telegram_username = update.message.from_user.username or f"telegram_{tg_user_id}"
    internal_id = get_internal_id(tg_user_id, telegram_username)

    UserManager.update_user_profile(internal_id, {key: value})
    await update.message.reply_text(f"✅ Remembered: {key} = {value}")


async def handle_identify(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    await update.message.reply_text(
        "❌ Direct /identify account linking is disabled for security."
    )


async def handle_reset(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /reset — any user can wipe their own conversation history.
    Routes through process_message so the logic is in one place and works
    identically across all connectors (Discord, API, etc.).
    """
    if not update.message or not update.message.from_user:
        return
    if not _runtime.workflow:
        await update.message.reply_text(presentation_message("unavailable"))
        return

    tg_user_id = update.message.from_user.id
    telegram_username = update.message.from_user.username or f"telegram_{tg_user_id}"
    internal_id = get_internal_id(tg_user_id, telegram_username)
    from services.navigation_conversation import clear_navigation

    clear_navigation(internal_id, update.message.chat_id)

    normalized_input = {
        "platform": "telegram",
        "external_user_id": tg_user_id,
        "external_chat_id": update.message.chat_id,
        "message_id": str(update.message.message_id),
        "text": "/reset",
        "timestamp": datetime.datetime.now(datetime.timezone.utc),
        "internal_id": internal_id,
    }
    result = await _runtime.workflow.process_message(normalized_input)
    await update.message.reply_text(result.get("text", "✅ Session reset."))


async def handle_history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /history — show how many messages are stored for this user.
    """
    if not update.message or not update.message.from_user:
        return
    if not _runtime.workflow:
        await update.message.reply_text(presentation_message("unavailable"))
        return

    tg_user_id = update.message.from_user.id
    telegram_username = update.message.from_user.username or f"telegram_{tg_user_id}"
    internal_id = get_internal_id(tg_user_id, telegram_username)

    normalized_input = {
        "platform": "telegram",
        "external_user_id": tg_user_id,
        "external_chat_id": update.message.chat_id,
        "message_id": str(update.message.message_id),
        "text": "/history",
        "timestamp": datetime.datetime.now(datetime.timezone.utc),
        "internal_id": internal_id,
    }
    result = await _runtime.workflow.process_message(normalized_input)
    await update.message.reply_text(result.get("text", "📊 Could not retrieve stats."))


async def handle_clear_memory(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.from_user:
        return
    tg_user_id = update.message.from_user.id
    telegram_username = update.message.from_user.username or f"telegram_{tg_user_id}"
    internal_id = get_internal_id(tg_user_id, telegram_username)

    if not is_master_user(internal_id):
        await update.message.reply_text(
            "❌ You are not authorized to use this command."
        )
        return

    sm = get_session_manager()
    args = context.args if hasattr(context, "args") else []
    if args and args[0] == "all":
        sm.clear_all_sessions()
        await update.message.reply_text("🧹 All conversational memory cleared.")
    else:
        sm.reset_user_all_channels(internal_id)
        await update.message.reply_text(
            "🧹 Your conversational memory has been cleared."
        )


async def handle_workflow_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Route deterministic owner controls through the shared workflow."""
    if not update.message or not update.effective_user or not _runtime.workflow:
        return
    user = update.effective_user
    internal_id = get_internal_id(user.id, user.username or f"telegram_{user.id}")
    raw_text = re.sub(
        r"^(/[a-zA-Z0-9_]+)@[A-Za-z0-9_]+",
        r"\1",
        (update.message.text or "").strip(),
    )
    replied = getattr(update.message, "reply_to_message", None)
    replied_text = (
        str(
            getattr(replied, "text", None) or getattr(replied, "caption", None) or ""
        ).strip()[:1000]
        if replied
        else ""
    )
    replied_from = getattr(replied, "from_user", None) if replied else None
    reply_to_from_bot = (
        bool(getattr(replied_from, "is_bot", False)) if replied else False
    )
    normalized_input = {
        "platform": "telegram",
        "external_user_id": user.id,
        "external_chat_id": update.message.chat_id,
        "message_id": str(update.message.message_id),
        "text": raw_text,
        "timestamp": datetime.datetime.now(datetime.timezone.utc),
        "internal_id": internal_id,
        "connector_account_id": os.getenv("TELEGRAM_BOT_USERNAME", "default"),
        **(
            {
                "reply_to_text": replied_text,
                "reply_to_from_bot": reply_to_from_bot,
            }
            if replied_text
            else {}
        ),
    }
    result = await _runtime.workflow.process_message(normalized_input)
    await reply_with_result(update.message, result, "Command unavailable.")


async def handle_voice_message(update: Update, persona: dict) -> Optional[str]:
    """
    Handle voice message from Telegram.
    """
    from utils.voice import transcribe_audio, get_voice_config_from_persona

    import tempfile

    voice = update.message.voice
    fd, audio_path = tempfile.mkstemp(prefix="telegram_voice_", suffix=".ogg")
    try:
        os.chmod(audio_path, 0o600)
    finally:
        os.close(fd)

    try:
        voice_file = await voice.get_file()
        await voice_file.download_to_drive(audio_path)

        logger.info(f"Downloaded voice message: {audio_path}")

        voice_config = get_voice_config_from_persona(persona)
        accent = voice_config.get("accent")
        language = voice_config.get("language", "en")

        transcribed_text = await transcribe_audio(
            audio_path,
            language=language,
            accent=accent,
            auto_detect=True,
        )

        return transcribed_text
    except Exception as e:
        logger.error(f"Error processing voice message: {e}")
        return None
    finally:
        if os.path.exists(audio_path):
            os.remove(audio_path)


def _take_pending_attachment(chat_id: int) -> Optional[PendingAttachment]:
    with _pending_lock:
        attachment = _pending_attachments.pop(chat_id, None)
    if attachment and time.time() - attachment.created_at > _ATTACHMENT_TTL_SECONDS:
        Path(attachment.path).unlink(missing_ok=True)
        return None
    return attachment


def _store_pending_attachment(chat_id: int, attachment: PendingAttachment) -> None:
    previous = _take_pending_attachment(chat_id)
    if previous:
        Path(previous.path).unlink(missing_ok=True)
    with _pending_lock:
        _pending_attachments[chat_id] = attachment


async def _process_and_reply(
    update: Update,
    user_message: str,
    internal_id: str,
    *,
    attachments: Optional[list[dict]] = None,
    force_voice: bool = False,
    reply_to_text: str = "",
    reply_to_from_bot: bool = False,
) -> None:
    normalized_input = {
        "platform": "telegram",
        "external_user_id": update.message.from_user.id,
        "external_chat_id": update.message.chat_id,
        "message_id": update.message.message_id,
        "text": user_message,
        "timestamp": datetime.datetime.now(datetime.timezone.utc),
        "internal_id": internal_id,
        "connector_account_id": os.getenv("TELEGRAM_BOT_USERNAME", "default"),
        "attachments": attachments or [],
        **(
            {
                "reply_to_text": reply_to_text[:1000],
                "reply_to_from_bot": bool(reply_to_from_bot),
            }
            if reply_to_text
            else {}
        ),
    }
    from memory.adaptation import apply_voice_modality_preference, text_reply_requested

    text_only = text_reply_requested(user_message)
    if text_only:
        apply_voice_modality_preference(internal_id, user_message, "telegram")
    from services.trained_voice.affect import current_cues

    voice_cues = getattr(user_message, "voice_cues", {})
    cue_token = current_cues.set(voice_cues)
    stream_editor = None
    stream_enabled = os.getenv("CURIE_TELEGRAM_STREAMING", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    want_voice = False
    try:
        from services.voice_delivery import (
            voice_input_reply_allowed,
            voice_replies_enabled,
            voice_reply_requested,
        )

        want_voice = not text_only and (
            (force_voice and voice_input_reply_allowed(internal_id, "telegram"))
            or voice_reply_requested(user_message)
            or voice_replies_enabled(internal_id, "telegram")
        )
    except Exception:
        want_voice = False

    if stream_enabled and not want_voice:
        from llm.streaming import ThrottledStreamEditor

        async def _send_preview(preview_text: str):
            return await update.message.reply_text(preview_text)

        async def _edit_preview(handle, preview_text: str) -> bool:
            try:
                if preview_text.endswith(" ▍"):
                    await handle.edit_text(preview_text)
                    return True
                rendered = telegram_html(professional_message_layout(preview_text))
                if len(rendered) > 4096:
                    return False
                try:
                    await handle.edit_text(
                        rendered, parse_mode="HTML", disable_web_page_preview=True
                    )
                except BadRequest:
                    await handle.edit_text(strip_markdown(preview_text))
                return True
            except Exception:
                return False

        stream_editor = ThrottledStreamEditor(_send_preview, _edit_preview)
        normalized_input["on_token"] = stream_editor.on_token

    typing_task = asyncio.create_task(_typing_heartbeat(update.message))
    try:
        result = await _runtime.workflow.process_message(normalized_input)
    finally:
        current_cues.reset(cue_token)
        typing_task.cancel()
        with suppress(asyncio.CancelledError):
            await typing_task
    response_text = result.get("text", "[Error: No response]")
    try:
        from services.voice_delivery import (
            synthesize_reply,
            voice_replies_enabled,
            voice_reply_requested,
            voice_input_reply_allowed,
        )

        if not text_only and (
            (force_voice and voice_input_reply_allowed(internal_id, "telegram"))
            or voice_reply_requested(user_message)
            or voice_replies_enabled(internal_id, "telegram")
        ):
            voice_path = await synthesize_reply(
                response_text,
                _runtime.workflow.persona,
                internal_id,
                **({"voice_cues": voice_cues} if voice_cues else {}),
            )
            if voice_path:
                try:
                    with open(voice_path, "rb") as audio:
                        if voice_path.endswith(".ogg"):
                            await update.message.reply_voice(voice=audio)
                        else:
                            await update.message.reply_audio(audio=audio)
                    return
                finally:
                    Path(voice_path).unlink(missing_ok=True)
    except Exception as exc:
        logger.warning("Telegram voice reply failed; sending text: %s", exc)
    if stream_editor is not None:
        if await stream_editor.finalize(response_text):
            return
        await stream_editor.discard(lambda h: h.delete())
    await reply_with_result(update.message, result, "[Error: No response]")


async def handle_media_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Download a bounded photo or document and process it locally."""
    if not _runtime.workflow or not update.message or not update.message.from_user:
        return
    message = update.message
    await message.reply_text(presentation_message("attachment"))
    media = message.photo[-1] if message.photo else message.document
    file_size = int(getattr(media, "file_size", 0) or 0)
    max_bytes = int(os.getenv("TELEGRAM_MAX_ATTACHMENT_BYTES", str(20 * 1024 * 1024)))
    if file_size > max_bytes:
        await message.reply_text(
            "That attachment is too large. The current limit is 20 MB."
        )
        return
    from services.media_ingestion import classify_attachment

    content_type = (
        getattr(media, "mime_type", None) or getattr(media, "content_type", None) or ""
    )
    filename = (
        getattr(media, "file_name", None)
        or f"telegram_{getattr(media, 'file_unique_id', media.file_id)}.jpg"
    )
    kind = "image" if message.photo else classify_attachment(filename, content_type)
    suffix = Path(filename).suffix or (".jpg" if kind == "image" else ".bin")
    fd, path = tempfile.mkstemp(prefix="curie_attachment_", suffix=suffix)
    os.close(fd)
    try:
        telegram_file = await media.get_file()
        await telegram_file.download_to_drive(path)
        caption = (message.caption or "").strip()
        internal_id = get_internal_id(
            message.from_user.id,
            message.from_user.username or f"telegram_{message.from_user.id}",
        )
        from services.media_ingestion import prepare_attachment_message

        user_message = await prepare_attachment_message(
            path,
            filename,
            caption,
            content_type=content_type,
            persona=_runtime.workflow.persona,
        )
        replied = getattr(message, "reply_to_message", None)
        replied_text = (
            str(
                getattr(replied, "text", None)
                or getattr(replied, "caption", None)
                or ""
            ).strip()[:1000]
            if replied
            else ""
        )
        replied_from = getattr(replied, "from_user", None) if replied else None
        reply_to_from_bot = (
            bool(getattr(replied_from, "is_bot", False)) if replied else False
        )
        await _process_and_reply(
            update,
            user_message,
            internal_id,
            attachments=[
                {
                    "id": str(getattr(media, "file_unique_id", media.file_id)),
                    "kind": kind,
                    "filename": filename,
                    "content_type": content_type,
                    "file_size": file_size,
                    "source": "telegram",
                }
            ],
            reply_to_text=replied_text,
            reply_to_from_bot=reply_to_from_bot,
        )
    except Exception as exc:
        logger.warning("Attachment processing failed: %s", exc)
        await message.reply_text(
            "I couldn't process that attachment safely. Please try sending it again."
        )
    finally:
        Path(path).unlink(missing_ok=True)


async def handle_location(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Accept a location pin only in the chat and user that supplied it."""
    from services.navigation_conversation import handle_navigation

    message = update.effective_message
    user = update.effective_user
    if message is None or user is None or message.location is None:
        return
    internal_id = get_internal_id(user.id, user.username or f"telegram_{user.id}")
    point = {
        "latitude": message.location.latitude,
        "longitude": message.location.longitude,
    }
    try:
        reply = await handle_navigation(
            internal_id,
            message.chat_id,
            location=point,
            refresh_only=update.edited_message is not None,
        )
    except (ValueError, TypeError):
        reply = "I couldn’t read that location. Please share a new location pin."
    if reply is None:
        return
    for chunk in split_telegram_message(reply):
        await message.reply_text(chunk, disable_web_page_preview=True)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Main message handler - normalize and process through ChatWorkflow."""
    if not update.message or not update.message.from_user:
        return
    if not _runtime.workflow:
        await update.message.reply_text(presentation_message("unavailable"))
        return

    tg_user_id = update.message.from_user.id
    telegram_username = update.message.from_user.username or f"telegram_{tg_user_id}"

    internal_id = get_internal_id(tg_user_id, telegram_username)
    attachment_descriptors: list[dict] = []

    if update.message.voice:
        user_message = await handle_voice_message(update, _runtime.workflow.persona)
        if not user_message:
            await update.message.reply_text(presentation_message("voice_unheard"))
            return
        await update.message.reply_text(f"🎤 I heard: {user_message}")
        attachment_descriptors.append(
            {
                "id": str(
                    getattr(
                        update.message.voice,
                        "file_unique_id",
                        update.message.message_id,
                    )
                ),
                "kind": "audio",
                "content_type": "audio/ogg",
                "file_size": int(getattr(update.message.voice, "file_size", 0) or 0),
                "source": "telegram_voice",
            }
        )
    else:
        user_message = update.message.text

    # A text reply to an earlier photo/document explicitly refers to that
    # attachment. Re-download it for this turn instead of asking the model to
    # infer what “it” means from text-only history.
    replied = getattr(update.message, "reply_to_message", None)
    replied_text = (
        str(
            getattr(replied, "text", None) or getattr(replied, "caption", None) or ""
        ).strip()[:1000]
        if replied
        else ""
    )
    replied_from_bot = bool(
        getattr(getattr(replied, "from_user", None), "is_bot", False)
        if replied
        else False
    )
    replied_media = None
    replied_is_photo = False
    if replied:
        replied_photos = getattr(replied, "photo", None) or []
        replied_media = (
            replied_photos[-1] if replied_photos else getattr(replied, "document", None)
        )
        replied_is_photo = bool(replied_photos)
    if replied_media and user_message:
        file_size = int(getattr(replied_media, "file_size", 0) or 0)
        max_bytes = int(
            os.getenv("TELEGRAM_MAX_ATTACHMENT_BYTES", str(20 * 1024 * 1024))
        )
        if file_size > max_bytes:
            await update.message.reply_text(
                "That referenced attachment is larger than 20 MB."
            )
            return
        filename = (
            getattr(replied_media, "file_name", None)
            or f"telegram_reply_{getattr(replied_media, 'file_unique_id', replied_media.file_id)}.jpg"
        )
        content_type = getattr(replied_media, "mime_type", None) or (
            "image/jpeg" if replied_is_photo else ""
        )
        suffix = Path(filename).suffix or (".jpg" if replied_is_photo else ".bin")
        fd, replied_path = tempfile.mkstemp(
            prefix="curie_replied_attachment_", suffix=suffix
        )
        os.close(fd)
        try:
            telegram_file = await replied_media.get_file()
            await telegram_file.download_to_drive(replied_path)
            from services.media_ingestion import prepare_attachment_message

            user_message = await prepare_attachment_message(
                replied_path,
                filename,
                user_message,
                content_type=content_type,
                persona=_runtime.workflow.persona,
            )
            attachment_descriptors.append(
                {
                    "id": str(
                        getattr(
                            replied_media,
                            "file_unique_id",
                            replied_media.file_id,
                        )
                    ),
                    "kind": "image" if replied_is_photo else "file",
                    "filename": filename,
                    "content_type": content_type,
                    "file_size": file_size,
                    "source": "telegram_reply",
                }
            )
        except Exception as exc:
            logger.warning("Referenced attachment processing failed: %s", exc)
            await update.message.reply_text(str(exc))
            return
        finally:
            Path(replied_path).unlink(missing_ok=True)

    pending = _take_pending_attachment(update.message.chat_id)
    if pending:
        try:
            from services.media_ingestion import prepare_attachment_message

            user_message = await prepare_attachment_message(
                pending.path,
                pending.filename,
                user_message,
                persona=_runtime.workflow.persona,
            )
            attachment_descriptors.append(
                {
                    "id": f"pending-{update.message.message_id}",
                    "kind": pending.kind,
                    "filename": pending.filename,
                    "source": "telegram_pending",
                }
            )
        except Exception as exc:
            logger.warning("Pending attachment processing failed: %s", exc)
            await update.message.reply_text(str(exc))
            return
        finally:
            Path(pending.path).unlink(missing_ok=True)

    from services.navigation_conversation import handle_navigation

    directions_reply = await handle_navigation(
        internal_id, update.message.chat_id, text=user_message
    )
    if directions_reply is not None:
        # Plain text preserves bullets and avoids interpreting place names as HTML.
        for chunk in split_telegram_message(directions_reply):
            await update.message.reply_text(chunk, disable_web_page_preview=True)
        return

    await _process_and_reply(
        update,
        user_message,
        internal_id,
        attachments=attachment_descriptors,
        force_voice=bool(update.message.voice),
        reply_to_text=replied_text,
        reply_to_from_bot=replied_from_bot,
    )


async def handle_reminders(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/reminders — list the user's upcoming reminders."""
    if not _runtime.workflow:
        await update.message.reply_text(presentation_message("unavailable"))
        return

    tg_user_id = update.message.from_user.id
    telegram_username = update.message.from_user.username or f"telegram_{tg_user_id}"
    internal_id = get_internal_id(tg_user_id, telegram_username)

    normalized_input = {
        "platform": "telegram",
        "external_user_id": tg_user_id,
        "external_chat_id": update.message.chat_id,
        "message_id": str(update.message.message_id),
        "text": "list my reminders",
        "timestamp": datetime.datetime.now(datetime.timezone.utc),
        "internal_id": internal_id,
    }
    result = await _runtime.workflow.process_message(normalized_input)
    await reply_with_result(update.message, result, "📅 No reminders found.")


async def close_voice_workers(application):
    from services.trained_voice.warm_speech_worker import close_speech_workers
    from services.trained_voice.warm_worker import close_recognition_workers

    await close_speech_workers()
    await close_recognition_workers()


def command_handlers() -> dict:
    """One registration table for visible commands and backwards-compatible controls."""
    handlers = {
        "start": handle_start,
        "help": handle_help,
        "whoami": handle_whoami,
        "identify": handle_identify,
        "busy": handle_busy,
        "resume": handle_resume,
        "voice": handle_voice_command,
        "voice_sample": handle_voice_sample,
        "voice_custom": handle_voice_custom,
        "voice_help": handle_voice_help,
        "remember": handle_remember,
        "reset": handle_reset,
        "history": handle_history,
        "reminders": handle_reminders,
        "poll": handle_poll,
        "clear_memory": handle_clear_memory,
    }
    for setting in ("profile", "accent", "speed", "warmth", "expression"):
        handlers[f"voice_{setting}"] = handle_voice_setting_command
    handlers.update(dict.fromkeys(WORKFLOW_COMMANDS, handle_workflow_command))
    return handlers


def start_telegram_bot(workflow: ChatWorkflow):
    """Start Telegram bot with shared ChatWorkflow."""
    _runtime.workflow = workflow

    telegram_token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not telegram_token:
        raise RuntimeError(
            "Telegram bot token not found in .env file or environment variables."
        )

    app = (
        ApplicationBuilder()
        .token(telegram_token)
        .post_init(notify_master_awake)
        .post_shutdown(close_voice_workers)
        .build()
    )
    # Store the application so send_message() can use it for proactive delivery
    _runtime.application = app

    for name, callback in command_handlers().items():
        app.add_handler(CommandHandler(name, callback))
    app.add_handler(MessageHandler(filters.COMMAND, handle_unknown_command))
    app.add_handler(MessageHandler(filters.LOCATION, handle_location))
    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & ~filters.UpdateType.EDITED_MESSAGE,
            handle_message,
        )
    )
    app.add_handler(MessageHandler(filters.VOICE, handle_message))
    app.add_handler(
        MessageHandler(filters.PHOTO | filters.Document.ALL, handle_media_message)
    )
    app.add_error_handler(handle_telegram_error)

    print("🤖 Telegram bot is running...")
    # main.py may run this connector in a worker thread alongside proactive
    # delivery. Signal handlers can only be installed from Python's main thread.
    try:
        app.run_polling(drop_pending_updates=True, stop_signals=None)
    finally:
        _runtime.application = None
        _runtime.loop = None
