# connectors/slack.py
"""
Slack connector – transport-only concerns.

Receives Slack events via Socket Mode (no public URL required), normalises
them to the standard ChatWorkflow format, and returns responses.

Requirements
------------
Install the optional Slack dependencies::

    pip install slack-bolt

Environment variables
---------------------
SLACK_BOT_TOKEN   – Bot OAuth token  (xoxb-...)
SLACK_APP_TOKEN   – App-level token  (xapp-...)  [required for Socket Mode]

Both tokens are created in the Slack app dashboard at https://api.slack.com/apps.
"""

import asyncio
from collections import OrderedDict
import datetime
import logging
import os
import re
import threading
import tempfile
import uuid
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import requests

from dotenv import load_dotenv

try:
    from slack_bolt import App as SlackApp
    from slack_bolt.adapter.socket_mode import SocketModeHandler

    SLACK_BOLT_AVAILABLE = True
except ImportError:
    SLACK_BOLT_AVAILABLE = False

from agent.chat_workflow import ChatWorkflow
from memory import UserManager

load_dotenv()
logger = logging.getLogger(__name__)

# Shared ChatWorkflow instance (set by main.py)
_workflow: Optional[ChatWorkflow] = None
_slack_app: Optional[Any] = None
_handler: Optional[Any] = None

# Bounded deduplication cache to stop @mention events from triggering both
# the `message` and `app_mention` handlers for the same (channel, ts).
_SEEN_EVENTS_LOCK = threading.Lock()
_SEEN_EVENTS: OrderedDict[tuple[str, str], None] = OrderedDict()
_SEEN_EVENTS_MAX = 512
_IGNORED_SUBTYPES = frozenset(
    {
        "bot_message",
        "message_changed",
        "message_deleted",
        "channel_join",
        "channel_leave",
    }
)
_SLACK_MAX_CHARS = 4000

# Dedicated asyncio event loop running in a background thread so that async
# ChatWorkflow calls can be dispatched from Slack Bolt's sync event handlers
# without creating a new event loop for every incoming message.
_async_loop: Optional[asyncio.AbstractEventLoop] = None
_async_loop_lock = threading.Lock()


def _ensure_async_loop() -> asyncio.AbstractEventLoop:
    """Return the long-lived event loop, creating it on first call."""
    global _async_loop
    with _async_loop_lock:
        if _async_loop is None or _async_loop.is_closed():
            _async_loop = asyncio.new_event_loop()
            t = threading.Thread(target=_async_loop.run_forever, daemon=True)
            t.start()
    return _async_loop


def _run_async(coro):
    """Schedule a coroutine on the persistent event loop and block until done."""
    loop = _ensure_async_loop()
    future = asyncio.run_coroutine_threadsafe(coro, loop)
    return future.result()


def set_workflow(workflow: ChatWorkflow) -> None:
    """Set the shared ChatWorkflow instance (called from main.py)."""
    global _workflow
    _workflow = workflow


def _get_internal_id(slack_user_id: str) -> str:
    """Map a Slack user ID to the internal UUID used across all platforms."""
    return UserManager.get_or_create_user_internal_id(
        channel="slack",
        external_id=slack_user_id,
        secret_username=f"slack_{slack_user_id}",
        updated_by="slack_bot",
    )


def _download_slack_file(file_info: dict, bot_token: str) -> tuple[str, str, str]:
    """Download one authenticated Slack file with strict host and size bounds."""
    url = file_info.get("url_private_download") or file_info.get("url_private") or ""
    parsed = urlparse(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or not (
            parsed.hostname == "slack.com" or parsed.hostname.endswith(".slack.com")
        )
    ):
        raise ValueError("Slack returned an invalid private file URL")
    max_bytes = int(os.getenv("SLACK_MAX_ATTACHMENT_BYTES", str(20 * 1024 * 1024)))
    if int(file_info.get("size") or 0) > max_bytes:
        raise ValueError(
            "That Slack attachment is too large. The current limit is 20 MB."
        )
    filename = file_info.get("name") or f"slack_{file_info.get('id', uuid.uuid4())}"
    raw_suffix = Path(os.path.basename(str(filename))).suffix.lower()
    suffix = raw_suffix if re.fullmatch(r"\.[a-z0-9]{1,12}", raw_suffix) else ".bin"
    fd, path = tempfile.mkstemp(prefix="curie_slack_", suffix=suffix)
    os.close(fd)
    total = 0
    try:
        with requests.get(
            url,
            headers={"Authorization": f"Bearer {bot_token}"},
            stream=True,
            timeout=30,
        ) as response:
            response.raise_for_status()
            with open(path, "wb") as output:
                for chunk in response.iter_content(64 * 1024):
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(
                            "That Slack attachment is too large. The current limit is 20 MB."
                        )
                    output.write(chunk)
        return path, filename, file_info.get("mimetype", "")
    except Exception:
        Path(path).unlink(missing_ok=True)
        raise


def _chunk_text(text: str, limit: int = _SLACK_MAX_CHARS) -> list[str]:
    if not text:
        return [""]
    return [text[i : i + limit] for i in range(0, len(text), limit)]


def _slack_streaming_enabled() -> bool:
    return os.getenv("CURIE_SLACK_STREAMING", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _create_slack_stream_editor(
    client: Any,
    channel_id: str,
    internal_id: str,
    *,
    thread_ts: str | None = None,
):
    """Build a ThrottledStreamEditor backed by Slack chat_postMessage/chat_update."""
    if not _slack_streaming_enabled() or client is None:
        return None
    try:
        from llm.streaming import ThrottledStreamEditor
        from services.voice_delivery import voice_replies_enabled

        if voice_replies_enabled(internal_id, "slack"):
            return None

        async def _send_preview(preview_text: str):
            kwargs: dict[str, Any] = {
                "channel": channel_id,
                "text": preview_text[:3900],
            }
            if thread_ts:
                kwargs["thread_ts"] = thread_ts
            resp = await asyncio.to_thread(client.chat_postMessage, **kwargs)
            if isinstance(resp, dict):
                return resp.get("ts")
            return (
                getattr(resp, "data", {}).get("ts") if hasattr(resp, "data") else None
            )

        async def _edit_preview(handle: Any, preview_text: str):
            if not handle:
                return
            try:
                await asyncio.to_thread(
                    client.chat_update,
                    channel=channel_id,
                    ts=str(handle),
                    text=preview_text[:3900],
                )
            except Exception:
                pass

        return ThrottledStreamEditor(
            _send_preview,
            _edit_preview,
            edit_interval=0.75,
            min_chars=20,
            max_preview_chars=3900,
        )
    except Exception:
        return None


def _mark_event_seen(channel_id: str, ts: str) -> bool:
    """Return True if this (channel_id, ts) was already seen."""
    if not channel_id or not ts:
        return False
    key = (str(channel_id), str(ts))
    with _SEEN_EVENTS_LOCK:
        if key in _SEEN_EVENTS:
            _SEEN_EVENTS.move_to_end(key)
            return True
        _SEEN_EVENTS[key] = None
        while len(_SEEN_EVENTS) > _SEEN_EVENTS_MAX:
            _SEEN_EVENTS.popitem(last=False)
    return False


def _should_ignore_event(event: dict) -> bool:
    if event.get("bot_id"):
        return True
    if event.get("subtype") in _IGNORED_SUBTYPES:
        return True
    return False


def _send_slack_sync(external_user_id: str, message: str) -> bool:
    if _slack_app is None:
        logger.warning("Slack app not initialized; cannot send proactive message")
        return False
    try:
        target = str(external_user_id).strip()
        if target.startswith(("C", "D", "G")):
            channel_id = target
        else:
            dm_response = _slack_app.client.conversations_open(users=target)
            channel_id = dm_response["channel"]["id"]
        for chunk in _chunk_text(message):
            _slack_app.client.chat_postMessage(channel=channel_id, text=chunk)
        return True
    except Exception as exc:
        logger.error(
            "Failed to send Slack proactive message to %s: %s", external_user_id, exc
        )
        return False


async def send_message(external_user_id: str, message: str) -> bool:
    """Send a proactive DM or channel message via Slack."""
    return await asyncio.to_thread(_send_slack_sync, external_user_id, message)


def stop_slack_bot() -> None:
    """Close the active Socket Mode handler if running."""
    global _handler
    handler = _handler
    _handler = None
    if handler is not None:
        try:
            handler.close()
        except Exception as exc:
            logger.debug("Error stopping Slack Socket Mode handler: %s", exc)


def start_slack_bot(workflow: ChatWorkflow) -> None:
    """Start the Slack bot using Socket Mode with the shared ChatWorkflow."""
    global _workflow, _slack_app, _handler
    _workflow = workflow

    if not SLACK_BOLT_AVAILABLE:
        raise RuntimeError(
            "slack-bolt is not installed. Install it with: pip install slack-bolt"
        )

    bot_token = os.getenv("SLACK_BOT_TOKEN")
    app_token = os.getenv("SLACK_APP_TOKEN")

    if not bot_token:
        raise RuntimeError("SLACK_BOT_TOKEN is not set. Add it to your .env file.")
    if not app_token:
        raise RuntimeError(
            "SLACK_APP_TOKEN is not set (required for Socket Mode). "
            "Add it to your .env file."
        )

    slack_app = SlackApp(token=bot_token)
    _slack_app = slack_app

    # ── Message handler ──────────────────────────────────────────────────────

    @slack_app.event("message")
    def handle_message(event, say, ack):
        """Handle incoming Slack messages."""
        ack()

        if not _workflow:
            say("❌ System not initialized.")
            return

        # Ignore messages from bots (including self) and edit/delete subtypes
        if _should_ignore_event(event):
            return

        slack_user_id = str(event.get("user") or "").strip()
        if not slack_user_id:
            return
        channel_id = event.get("channel", slack_user_id)
        ts = event.get("ts", "")
        thread_ts = event.get("thread_ts")
        text = event.get("text", "") or ""
        files = event.get("files") or []

        if not text and not files:
            return
        if _mark_event_seen(channel_id, ts):
            return

        def _say_reply(msg_text: str) -> None:
            if thread_ts:
                say(msg_text, thread_ts=thread_ts)
            else:
                say(msg_text)

        internal_id = _get_internal_id(slack_user_id)
        attachment_descriptors: list[dict] = []
        if files:
            _say_reply("I’m checking the attachment now, mon ami.")
        for file_info in files[:5]:
            media_path = None
            try:
                media_path, filename, content_type = _download_slack_file(
                    file_info, bot_token
                )
                attachment_descriptors.append(
                    {
                        "id": str(file_info.get("id") or filename),
                        "kind": (
                            "image"
                            if str(content_type).startswith("image/")
                            else "file"
                        ),
                        "filename": filename,
                        "content_type": content_type,
                        "size_bytes": int(file_info.get("size") or 0),
                        "source": "slack",
                    }
                )
                from services.media_ingestion import prepare_attachment_message

                text = _run_async(
                    prepare_attachment_message(
                        media_path,
                        filename,
                        text,
                        content_type=content_type,
                        persona=_workflow.persona,
                    )
                )
            except Exception as exc:
                logger.warning("Slack attachment processing failed: %s", exc)
                _say_reply("I couldn't read that attachment safely. Please try again.")
                return
            finally:
                if media_path:
                    Path(media_path).unlink(missing_ok=True)

        normalized_input = {
            "platform": "slack",
            "external_user_id": slack_user_id,
            "external_chat_id": channel_id,
            "message_id": ts or str(uuid.uuid4()),
            "text": text,
            "timestamp": datetime.datetime.now(datetime.timezone.utc),
            "internal_id": internal_id,
            "connector_account_id": str(event.get("team") or "default"),
            "attachments": attachment_descriptors,
        }

        stream_editor = _create_slack_stream_editor(
            slack_app.client,
            channel_id,
            internal_id,
            thread_ts=thread_ts,
        )
        if stream_editor is not None:
            normalized_input["on_token"] = stream_editor.on_token

        # Dispatch to the persistent shared event loop so a new loop is not
        # created for every message (Bolt sync handlers run in worker threads).
        try:
            result = _run_async(_workflow.process_message(normalized_input))
        except Exception as exc:
            logger.error("Slack workflow error: %s", exc, exc_info=True)
            _say_reply("Sorry, I hit an error handling that message. Please try again.")
            return
        response_text = result.get("text", "[Error: No response]")
        if stream_editor is not None:
            if len(response_text) <= 3900 and _run_async(
                stream_editor.finalize(response_text)
            ):
                return
            _run_async(
                stream_editor.discard(
                    lambda h: asyncio.to_thread(
                        slack_app.client.chat_delete,
                        channel=channel_id,
                        ts=str(h),
                    )
                )
            )
        try:
            from services.voice_delivery import synthesize_reply, voice_replies_enabled

            if voice_replies_enabled(internal_id, "slack"):
                voice_path = _run_async(
                    synthesize_reply(response_text, _workflow.persona, internal_id)
                )
                if voice_path:
                    try:
                        upload_kwargs = {
                            "channel": channel_id,
                            "file": voice_path,
                            "filename": os.path.basename(voice_path),
                            "title": "Curie voice reply",
                        }
                        if thread_ts:
                            upload_kwargs["thread_ts"] = thread_ts
                        slack_app.client.files_upload_v2(**upload_kwargs)
                        return
                    finally:
                        Path(voice_path).unlink(missing_ok=True)
        except Exception as exc:
            logger.warning("Slack voice reply failed; sending text: %s", exc)
        for chunk in _chunk_text(response_text):
            _say_reply(chunk)

    # ── App mention handler (@Curie …) ───────────────────────────────────────

    @slack_app.event("app_mention")
    def handle_mention(event, say, ack):
        """Handle @-mentions of the bot."""
        ack()
        cleaned_event = dict(event)
        raw_text = str(cleaned_event.get("text") or "")
        cleaned_event["text"] = re.sub(r"^(?:<@[A-Z0-9]+>\s*)+", "", raw_text).strip()
        handle_message(cleaned_event, say, lambda: None)

    print("🤖 Slack bot is running (Socket Mode)…")
    handler = SocketModeHandler(slack_app, app_token)
    _handler = handler
    handler.start()
