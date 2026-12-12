# connectors/signal.py
"""
Signal connector – transport-only concerns.

Bridges the Curie AI workflow with Signal Messenger via a local
signal-cli REST API server (https://github.com/bbernhard/signal-cli-rest-api).

Architecture
------------
Signal does not provide an official bot API.  This connector uses the
signal-cli REST API, a lightweight self-hosted bridge that exposes Signal
over HTTP/WebSocket.

                ┌─────────────────────────────┐
  Signal ──────►│  signal-cli REST API (local)│◄──► This connector
  Network       └─────────────────────────────┘

Setup
-----
1. Run the signal-cli REST API server::

       docker run -p 8080:8080 bbernhard/signal-cli-rest-api

2. Register/link your Signal account via the REST API::

       curl -X POST http://localhost:8080/v1/register/+1234567890

3. Set environment variables::

       SIGNAL_CLI_API_URL=http://localhost:8080
       SIGNAL_PHONE_NUMBER=+1234567890          # bot's phone number

Environment variables
---------------------
SIGNAL_CLI_API_URL      – Base URL of the signal-cli REST API server
SIGNAL_PHONE_NUMBER     – The Signal phone number registered for the bot
SIGNAL_POLL_INTERVAL    – Seconds between message polling (default: 2)
"""

import asyncio
import datetime
import logging
import os
import threading
import uuid
from typing import Optional

import requests
from dotenv import load_dotenv

from agent.chat_workflow import ChatWorkflow
from memory import UserManager

load_dotenv()
logger = logging.getLogger(__name__)

# Shared ChatWorkflow instance (set by main.py)
_workflow: Optional[ChatWorkflow] = None

_API_URL = os.getenv("SIGNAL_CLI_API_URL", "http://localhost:8080")
_PHONE = os.getenv("SIGNAL_PHONE_NUMBER", "")
_POLL_INTERVAL = max(0.5, float(os.getenv("SIGNAL_POLL_INTERVAL", "2")))
_stop_event = threading.Event()

# Dedicated asyncio event loop running in a background thread so that async
# ChatWorkflow calls can be dispatched from the synchronous polling loop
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


def _get_internal_id(phone_number: str) -> str:
    """Map a Signal phone number to the internal UUID used across all platforms."""
    return UserManager.get_or_create_user_internal_id(
        channel="signal",
        external_id=phone_number,
        secret_username=f"signal_{phone_number}",
        updated_by="signal_bot",
    )


def _send_signal_message(recipient: str, text: str) -> bool:
    """Send a Signal message via the signal-cli REST API."""
    api_url = os.getenv("SIGNAL_CLI_API_URL", _API_URL)
    phone = os.getenv("SIGNAL_PHONE_NUMBER", _PHONE)
    if not phone:
        logger.warning("SIGNAL_PHONE_NUMBER is not set; cannot send Signal message")
        return False
    try:
        resp = requests.post(
            f"{api_url}/v2/send",
            json={"message": text, "number": phone, "recipients": [recipient]},
            timeout=10,
        )
        resp.raise_for_status()
        return True
    except Exception as exc:
        logger.error("Failed to send Signal message to %s: %s", recipient, exc)
        return False


async def send_message(external_user_id: str, message: str) -> bool:
    """Send a proactive Signal message via the signal-cli REST API."""
    return await asyncio.to_thread(_send_signal_message, external_user_id, message)


def stop_signal_bot() -> None:
    """Signal the polling loop to exit cleanly."""
    _stop_event.set()


def _receive_signal_messages(*, raise_on_error: bool = False) -> list:
    """Poll for new Signal messages from the signal-cli REST API."""
    api_url = os.getenv("SIGNAL_CLI_API_URL", _API_URL)
    phone = os.getenv("SIGNAL_PHONE_NUMBER", _PHONE)
    try:
        resp = requests.get(
            f"{api_url}/v1/receive/{phone}",
            timeout=10,
        )
        resp.raise_for_status()
        return resp.json() or []
    except Exception as exc:
        logger.error("Failed to receive Signal messages: %s", exc)
        if raise_on_error:
            raise
        return []


def _process_envelope(envelope: dict) -> None:
    """Process a single Signal message envelope (both nested and flat shapes)."""
    if not _workflow or not isinstance(envelope, dict):
        return

    inner = (
        envelope["envelope"] if isinstance(envelope.get("envelope"), dict) else envelope
    )
    data_msg = inner.get("dataMessage") or {}
    text = data_msg.get("message", "")
    source = inner.get("source") or inner.get("sourceNumber") or ""

    if not text or not source:
        return

    internal_id = _get_internal_id(source)
    normalized_input = {
        "platform": "signal",
        "external_user_id": source,
        "external_chat_id": source,
        "message_id": str(uuid.uuid4()),
        "text": text,
        "timestamp": datetime.datetime.now(datetime.timezone.utc),
        "internal_id": internal_id,
    }

    # The Signal polling loop runs in a plain thread (no asyncio event loop),
    # so we dispatch through the persistent shared loop.
    result = _run_async(_workflow.process_message(normalized_input))
    response_text = result.get("text", "[Error: No response]")
    _send_signal_message(source, response_text)


def start_signal_bot(workflow: ChatWorkflow) -> None:
    """Start the Signal bot polling loop with the shared ChatWorkflow."""
    global _workflow
    _workflow = workflow
    _stop_event.clear()

    phone = os.getenv("SIGNAL_PHONE_NUMBER", _PHONE)
    api_url = os.getenv("SIGNAL_CLI_API_URL", _API_URL)
    if not phone:
        raise RuntimeError("SIGNAL_PHONE_NUMBER is not set. Add it to your .env file.")

    print(f"📡 Signal bot polling {api_url} as {phone} …")

    # Exponential back-off on consecutive failures to avoid log-spam and
    # wasted CPU when the signal-cli REST API is unavailable.
    _backoff = _POLL_INTERVAL
    _MAX_BACKOFF = 60.0

    while not _stop_event.is_set():
        try:
            envelopes = _receive_signal_messages(raise_on_error=True)
            for envelope in envelopes:
                try:
                    _process_envelope(envelope)
                except Exception as exc:
                    logger.error("Error processing Signal envelope: %s", exc)
            # Reset back-off on a successful poll cycle.
            _backoff = _POLL_INTERVAL
        except Exception as exc:
            logger.error("Signal polling error: %s", exc)
            _backoff = min(_backoff * 2, _MAX_BACKOFF)

        if _stop_event.wait(_backoff):
            break
