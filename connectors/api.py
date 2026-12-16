import asyncio
import html
import os
import datetime
import tempfile
import uuid
import json
import logging
import time
import threading
import re
import secrets
from typing import Optional, NoReturn
from dotenv import load_dotenv
from fastapi import (
    FastAPI,
    HTTPException,
    Request,
    WebSocket,
    WebSocketDisconnect,
    UploadFile,
    File,
    Form,
    Header,
)
from fastapi.responses import JSONResponse, StreamingResponse, HTMLResponse
from pydantic import BaseModel, Field
from agent.chat_workflow import ChatWorkflow
from memory import UserManager
from memory.session_store import get_session_manager
from utils.db import is_master_user
from services.api_voice_runtime import (
    begin_request,
    fail_request,
    finish_request,
    validate_message,
    voice_session_manager,
    now_ms,
)

load_dotenv()
logger = logging.getLogger(__name__)

# Compiled UUID regex used to validate idempotency_key values.
# Exported at module level so tests can import the production pattern
# instead of maintaining a duplicate.
_IDEMPOTENCY_KEY_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

app = FastAPI(title="Curie AI API")

_PUBLIC_API_PATHS = frozenset(
    {
        "/",
        "/health",
        "/oauth/google/callback",
        "/oauth/schwab/callback",
        "/oauth/x/callback",
    }
)
# Mounted webhook sub-apps enforce their own platform signature/secret auth.
_MOUNTED_WEBHOOK_PATHS = {"/teams/messages", "/line/webhook", "/kakao/webhook"}


def _api_auth_token() -> str:
    return os.getenv("CURIE_API_AUTH_TOKEN", "").strip()


def _extract_request_token(headers) -> str:
    auth = str(headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return str(headers.get("x-curie-api-token") or "").strip()


def _is_allowed_ws_origin(origin: str | None) -> bool:
    if not origin:
        return True
    from urllib.parse import urlsplit

    parsed = urlsplit(origin.strip())
    host = (parsed.hostname or "").casefold()
    if parsed.scheme in {"http", "https"} and host in {
        "127.0.0.1",
        "localhost",
        "::1",
    }:
        return True
    extra = {
        item.strip().rstrip("/").casefold()
        for item in os.getenv("CURIE_ALLOWED_ORIGINS", "").split(",")
        if item.strip()
    }
    return origin.strip().rstrip("/").casefold() in extra


@app.middleware("http")
async def _enforce_api_token_middleware(request: Request, call_next):
    configured = _api_auth_token()
    path = request.url.path
    if (
        configured
        and path not in _PUBLIC_API_PATHS
        and not (request.method == "POST" and path in _MOUNTED_WEBHOOK_PATHS)
    ):
        provided = _extract_request_token(request.headers)
        if not provided or not secrets.compare_digest(configured, provided):
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
    return await call_next(request)


# Shared workflow instance (set by main.py)
_workflow = None

# Active WebSocket connections
active_connections = []
active_connections_lock = threading.Lock()

# Track generated voice files for cleanup (filename: timestamp)
_voice_files = {}
_voice_files_lock = threading.Lock()

# Voice file TTL in seconds (default: 1 hour)
VOICE_FILE_TTL = int(os.getenv("VOICE_FILE_TTL", "3600"))


def cleanup_old_voice_files() -> NoReturn:
    """
    Periodically clean up expired voice files.

    This function runs indefinitely in a daemon thread and never returns.
    It is designed to be run as a background task that continuously monitors
    and removes expired voice files from the /tmp directory.
    """
    while True:
        try:
            time.sleep(300)  # Run every 5 minutes
            current_time = time.time()
            sessions = voice_session_manager()
            if sessions is not None:
                expired_files = sessions.expired_artifacts(now_ms(), 10_000)
            else:
                with _voice_files_lock:
                    expired_files = [
                        filename
                        for filename, created_time in _voice_files.items()
                        if current_time - created_time > VOICE_FILE_TTL
                    ]
            temp_root = os.path.realpath(tempfile.gettempdir())
            with _voice_files_lock:
                for filename in expired_files:
                    file_path = os.path.realpath(os.path.join(temp_root, filename))
                    if os.path.commonpath([temp_root, file_path]) != temp_root:
                        _voice_files.pop(filename, None)
                        continue
                    try:
                        if os.path.exists(file_path):
                            os.remove(file_path)
                            logger.info(f"Cleaned up expired voice file: {filename}")
                    except Exception as e:
                        logger.warning(f"Failed to delete {filename}: {e}")
                    finally:
                        _voice_files.pop(filename, None)
        except Exception as e:
            logger.error(f"Error in voice file cleanup: {e}")


# Start cleanup thread
_cleanup_thread = threading.Thread(target=cleanup_old_voice_files, daemon=True)
_cleanup_thread.start()


def set_workflow(workflow: ChatWorkflow):
    """Set the shared ChatWorkflow instance (called from main.py)."""
    global _workflow
    _workflow = workflow


def get_internal_id(user_id: str, username: Optional[str] = None) -> str:
    """
    Get or create internal user ID for API users.

    Args:
        user_id: External user ID from API client
        username: Optional username for the user

    Returns:
        Internal user ID (UUID string)
    """
    return UserManager.get_or_create_user_internal_id(
        channel="api",
        external_id=user_id,
        secret_username=username or user_id,
        updated_by="api",
    )


class MessageRequest(BaseModel):
    user_id: str = Field(..., min_length=1, max_length=256, pattern=r"^\S+.*\S+$|^\S$")
    message: str = Field(
        ..., min_length=1, max_length=10000, pattern=r"^\S+[\s\S]*\S+$|^\S$"
    )
    idempotency_key: Optional[str] = None  # Optional: for idempotency
    voice_response: bool = False  # Optional: request voice response
    username: Optional[str] = None  # Optional: username for memory management
    stream: bool = False  # Optional: stream SSE deltas when True
    reply_to_text: Optional[str] = None  # Optional: quoted reply context
    reply_to_from_bot: Optional[bool] = None
    # Pattern ensures no leading/trailing whitespace and non-empty content


class MessageResponse(BaseModel):
    text: str
    timestamp: str
    model_used: str
    processing_time_ms: float
    voice_url: Optional[str] = None  # Optional: URL to voice response


class VoiceTranscriptionRequest(BaseModel):
    user_id: str
    language: str = "en"
    accent: Optional[str] = None


def _chat_message_id(req: MessageRequest) -> str:
    try:
        validated = validate_message(req.user_id, req.message, req.idempotency_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    message_id = (
        validated["request_id"]
        if validated is not None
        else (req.idempotency_key or str(uuid.uuid4()))
    )
    if (
        validated is None
        and req.idempotency_key
        and not _IDEMPOTENCY_KEY_RE.match(req.idempotency_key)
    ):
        raise HTTPException(
            status_code=400, detail="idempotency_key must be a valid UUID format"
        )
    return message_id


def _chat_input(req: MessageRequest, message_id: str, internal_id: str) -> dict:
    quote = {}
    if req.reply_to_text and req.reply_to_text.strip():
        quote["reply_to_text"] = req.reply_to_text.strip()[:1000]
        if req.reply_to_from_bot is not None:
            quote["reply_to_from_bot"] = req.reply_to_from_bot
    return {
        "platform": "api",
        "external_user_id": req.user_id,
        "external_chat_id": req.user_id,  # For API, use user_id as chat_id
        "message_id": message_id,
        "text": req.message,
        **quote,
        "timestamp": datetime.datetime.now(datetime.timezone.utc),
        "internal_id": internal_id,
        "connector_account_id": os.getenv("CURIE_API_INSTANCE_ID", "default"),
        "attachments": [],
    }


@app.post("/chat", response_model=MessageResponse)
async def chat_api(req: MessageRequest):
    """
    Main chat endpoint - normalized interface using ChatWorkflow.

    Example request:
    {
        "user_id": "user123",
        "message": "Hello, how are you?",
        "idempotency_key": "optional-uuid-for-dedup",
        "voice_response": false,
        "stream": false
    }
    """
    if not _workflow:
        raise HTTPException(status_code=500, detail="System not initialized")

    if req.stream:
        return await chat_stream_api(req)

    message_id = _chat_message_id(req)
    try:
        admission = begin_request(message_id, req.user_id, "chat")
    except PermissionError:
        raise HTTPException(
            status_code=403, detail="Idempotency key belongs to another user"
        ) from None
    lease_token = None
    if admission is not None:
        outcome = admission["outcome"]
        if outcome == "replay":
            return MessageResponse(**admission["response"])
        if outcome == "in_progress":
            raise HTTPException(
                status_code=409, detail="Request is already in progress"
            )
        if outcome == "owner_busy":
            raise HTTPException(
                status_code=429, detail="Too many requests for this user"
            )
        if outcome == "overloaded":
            raise HTTPException(
                status_code=503, detail="Curie is handling too many requests"
            )
        lease_token = int(admission["lease_token"])

    # Normalize to standard ChatWorkflow format
    # Compute internal_id upfront using the same helper as /clear_memory so
    # all API endpoints resolve to the same profile for a given user_id.
    internal_id = get_internal_id(req.user_id, req.username)
    normalized_input = _chat_input(req, message_id, internal_id)

    try:
        result = await _workflow.process_message(normalized_input)
        voice_url = None
        if req.voice_response:
            try:
                from services.voice_delivery import synthesize_reply

                voice_path = await synthesize_reply(
                    result["text"], _workflow.persona, internal_id
                )
                if voice_path:
                    voice_filename = os.path.basename(voice_path)
                    voice_url = f"/audio/{voice_filename}"
                    sessions = voice_session_manager()
                    if sessions is not None:
                        sessions.register_artifact(
                            voice_filename, now_ms(), VOICE_FILE_TTL * 1000
                        )
                    with _voice_files_lock:
                        _voice_files[voice_filename] = time.time()
                    logger.info("Generated voice response: %s", voice_url)
            except Exception as exc:
                logger.error("Failed to generate voice response: %s", exc)
        response = {
            "text": result["text"],
            "timestamp": result["timestamp"].isoformat(),
            "model_used": result["model_used"],
            "processing_time_ms": result["processing_time_ms"],
            "voice_url": voice_url,
        }
        if lease_token is not None:
            finish_request(message_id, lease_token, response)
        return MessageResponse(**response)
    except BaseException:
        if lease_token is not None:
            fail_request(message_id, lease_token)
        raise


@app.post("/chat/stream")
async def chat_stream_api(req: MessageRequest):
    """Stream Server-Sent Events (SSE) deltas and final verified reply."""
    if not _workflow:
        raise HTTPException(status_code=500, detail="System not initialized")
    message_id = _chat_message_id(req)
    internal_id = get_internal_id(req.user_id, req.username)
    event_queue: asyncio.Queue[tuple[str, dict] | None] = asyncio.Queue()
    emitted_any = False

    async def _on_token(delta: str) -> None:
        nonlocal emitted_any
        if delta:
            emitted_any = True
            await event_queue.put(("delta", {"text": delta}))

    normalized_input = _chat_input(req, message_id, internal_id)
    normalized_input["on_token"] = _on_token

    async def _run_turn() -> None:
        try:
            result = await _workflow.process_message(normalized_input)
            final_text = str(result.get("text") or "")
            if not emitted_any and final_text:
                await event_queue.put(("delta", {"text": final_text}))
            await event_queue.put(
                (
                    "done",
                    {
                        "text": final_text,
                        "timestamp": (
                            result["timestamp"].isoformat()
                            if hasattr(result.get("timestamp"), "isoformat")
                            else str(result.get("timestamp") or "")
                        ),
                        "model_used": str(result.get("model_used") or ""),
                        "processing_time_ms": float(
                            result.get("processing_time_ms") or 0.0
                        ),
                    },
                )
            )
        except Exception as exc:
            await event_queue.put(("error", {"detail": str(exc)[:200]}))
        finally:
            await event_queue.put(None)

    async def _sse_generator():
        worker = asyncio.create_task(_run_turn())
        try:
            while True:
                item = await event_queue.get()
                if item is None:
                    break
                event_name, payload = item
                yield f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        finally:
            if not worker.done():
                worker.cancel()
                try:
                    await worker
                except BaseException:
                    pass

    return StreamingResponse(
        _sse_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.get("/health")
async def health_check():
    """Health check endpoint."""
    from services.runtime_health import capability_health

    health = capability_health(workflow_ready=_workflow is not None)
    return {
        **health,
        "workflow_initialized": _workflow is not None,
        "cache_stats": _workflow.get_cache_stats() if _workflow else {},
    }


@app.get("/capabilities")
async def capabilities(include_unavailable: bool = False):
    """Return versioned, runtime-verified capability metadata."""
    from contracts import discover_capabilities

    return discover_capabilities(include_unavailable=include_unavailable)


def _require_setup_token(value: str | None) -> None:
    configured = os.getenv("CURIE_SETUP_TOKEN", "")
    if not configured or not value or not secrets.compare_digest(configured, value):
        raise HTTPException(status_code=403, detail="Invalid setup token")


def _require_master_owner(owner_id: str) -> None:
    if not is_master_user(owner_id):
        raise HTTPException(status_code=403, detail="OAuth connections are owner-only")


@app.get("/oauth/google/start")
async def google_oauth_start(
    owner_id: str,
    product: str = "gmail",
    write: bool = True,
    x_curie_setup_token: str | None = Header(None),
):
    """Begin an owner-only Google OAuth flow; secrets never pass through chat."""
    _require_setup_token(x_curie_setup_token)
    _require_master_owner(owner_id)
    from connectors.google_oauth import authorization_url

    return {
        "authorization_url": authorization_url(owner_id, product=product, write=write)
    }


@app.get("/oauth/schwab/start")
async def schwab_oauth_start(
    owner_id: str, x_curie_setup_token: str | None = Header(None)
):
    _require_setup_token(x_curie_setup_token)
    _require_master_owner(owner_id)
    from connectors.schwab import authorization_url

    try:
        return {"authorization_url": authorization_url(owner_id)}
    except RuntimeError:
        raise HTTPException(
            status_code=503,
            detail="Schwab app credentials and HTTPS callback must be configured",
        ) from None


_OAUTH_HTML_HEADERS = {
    "Content-Security-Policy": "default-src 'none'",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}


def _safe_upload_suffix(filename: str | None) -> str:
    """Return a strictly alphanumeric file extension (max 12 chars) or '.bin'."""
    raw = str(filename or "attachment")
    if "\x00" in raw:
        return ".bin"
    base = os.path.basename(raw)
    ext = os.path.splitext(base)[1].lower()
    return ext if re.fullmatch(r"\.[a-z0-9]{1,12}", ext) else ".bin"


def _create_private_temp_file(prefix: str, suffix: str) -> str:
    """Create an owner-only (0600) temporary file safely via tempfile."""
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=suffix)
    try:
        os.chmod(path, 0o600)
    finally:
        os.close(fd)
    return path


@app.get("/oauth/schwab/callback")
async def schwab_oauth_callback(state: str, code: str):
    from connectors.schwab import exchange_authorization_code

    try:
        await exchange_authorization_code(state, code)
    except Exception:
        # Do not log callback codes, tokens, response bodies or exception URLs.
        return HTMLResponse(
            "Schwab connection failed. Restart setup in Curie.",
            status_code=400,
            headers=_OAUTH_HTML_HEADERS,
        )
    return HTMLResponse(
        "Schwab connected for portfolio reading. You can close this window.",
        headers=_OAUTH_HTML_HEADERS,
    )


@app.get("/oauth/google/callback")
async def google_oauth_callback(state: str, code: str):
    from connectors.google_oauth import exchange_authorization_code

    try:
        _, product = await exchange_authorization_code(state, code)
    except Exception:
        logger.exception("Google OAuth callback failed")
        return HTMLResponse(
            "Google connection failed. Return to Curie and retry setup.",
            status_code=400,
            headers=_OAUTH_HTML_HEADERS,
        )
    safe_product = html.escape(str(product), quote=True)
    return HTMLResponse(
        f"Google {safe_product} connected. You can close this window.",
        headers=_OAUTH_HTML_HEADERS,
    )


@app.get("/oauth/x/start")
async def x_oauth_start(
    owner_id: str,
    x_curie_setup_token: str | None = Header(None),
):
    _require_setup_token(x_curie_setup_token)
    _require_master_owner(owner_id)
    from connectors.twitter import authorization_url

    return {"authorization_url": authorization_url(owner_id)}


@app.get("/oauth/x/callback")
async def x_oauth_callback(state: str, code: str):
    from connectors.twitter import exchange_authorization_code

    try:
        await exchange_authorization_code(state, code)
    except Exception:
        logger.exception("X OAuth callback failed")
        return HTMLResponse(
            "X connection failed. Return to Curie and retry setup.",
            status_code=400,
            headers=_OAUTH_HTML_HEADERS,
        )
    return HTMLResponse(
        "X connected. You can close this window.",
        headers=_OAUTH_HTML_HEADERS,
    )


@app.get("/oauth/status")
async def oauth_status(
    owner_id: str,
    x_curie_setup_token: str | None = Header(None),
):
    _require_setup_token(x_curie_setup_token)
    _require_master_owner(owner_id)
    from services.credential_vault import credential_configured

    return {
        "gmail": credential_configured(owner_id, "google:gmail"),
        "calendar": credential_configured(owner_id, "google:calendar"),
        "x": credential_configured(owner_id, "x"),
        "schwab": credential_configured(owner_id, "schwab"),
    }


@app.get("/diagnostics/trends")
async def diagnostics_trends(
    owner_id: str,
    hours: int = 24,
    bucket_minutes: int = 30,
    x_curie_setup_token: str | None = Header(None),
):
    """Owner-only resource and latency trend series for the dashboard."""
    _require_setup_token(x_curie_setup_token)
    _require_master_owner(owner_id)
    from services.self_diagnostics import diagnostic_monitor

    return diagnostic_monitor.trends(
        owner_id=owner_id,
        hours=max(1, min(hours, 168)),
        bucket_minutes=max(5, min(bucket_minutes, 360)),
    )


@app.get("/resource-budgets")
async def resource_budgets(
    owner_id: str,
    x_curie_setup_token: str | None = Header(None),
):
    """Owner-only per-feature limits, usage, and current throttle mode."""
    _require_setup_token(x_curie_setup_token)
    _require_master_owner(owner_id)
    from services.resource_governor import resource_governor

    return resource_governor.snapshot(owner_id)


@app.get("/reminders")
async def list_reminders_api(user_id: str):
    """
    List upcoming reminders for a user.

    Example: GET /reminders?user_id=user123
    """
    if not _workflow:
        raise HTTPException(status_code=500, detail="System not initialized")

    message_id = str(uuid.uuid4())
    internal_id = get_internal_id(user_id)
    normalized_input = {
        "platform": "api",
        "external_user_id": user_id,
        "external_chat_id": user_id,
        "message_id": message_id,
        "text": "list my reminders",
        "timestamp": datetime.datetime.now(datetime.timezone.utc),
        "internal_id": internal_id,
    }
    result = await _workflow.process_message(normalized_input)
    return {"text": result["text"], "model_used": result["model_used"]}


@app.delete("/reminders")
async def delete_reminders_api(user_id: str, index: Optional[int] = None):
    """
    Delete a reminder (or all reminders) for a user.

    - DELETE /reminders?user_id=user123          → delete all
    - DELETE /reminders?user_id=user123&index=1  → delete reminder #1
    """
    if not _workflow:
        raise HTTPException(status_code=500, detail="System not initialized")

    text = f"delete reminder {index}" if index is not None else "cancel all reminders"
    message_id = str(uuid.uuid4())
    internal_id = get_internal_id(user_id)
    normalized_input = {
        "platform": "api",
        "external_user_id": user_id,
        "external_chat_id": user_id,
        "message_id": message_id,
        "text": text,
        "timestamp": datetime.datetime.now(datetime.timezone.utc),
        "internal_id": internal_id,
    }
    result = await _workflow.process_message(normalized_input)
    return {"text": result["text"], "model_used": result["model_used"]}


@app.websocket("/ws/chat")
async def websocket_chat(websocket: WebSocket):
    """
    WebSocket endpoint for real-time chat.

    Client sends: {"user_id": "user123", "message": "Hello"}
    Server responds: {"text": "Response", "timestamp": "...", "model_used": "..."}
    """
    if not _is_allowed_ws_origin(websocket.headers.get("origin")):
        await websocket.close(code=1008)
        return
    configured = _api_auth_token()
    if configured:
        provided = (
            _extract_request_token(websocket.headers)
            or str(websocket.query_params.get("token") or "").strip()
        )
        if not provided or not secrets.compare_digest(configured, provided):
            await websocket.close(code=1008)
            return
    await websocket.accept()
    sessions = voice_session_manager()
    session_id = None
    session_owner = None
    if sessions is None:
        with active_connections_lock:
            active_connections.append(websocket)

    try:
        while True:
            # Receive message from client
            data = await websocket.receive_json()

            if not _workflow:
                await websocket.send_json({"error": "System not initialized"})
                continue

            user_id = data.get("user_id")
            message = data.get("message")

            if not user_id or not message:
                await websocket.send_json({"error": "Missing user_id or message"})
                continue

            if session_owner is not None and session_owner != user_id:
                await websocket.send_json(
                    {"error": "A live session cannot change users"}
                )
                continue
            session_owner = user_id
            session_token = None
            if sessions is not None:
                try:
                    session = json.loads(
                        sessions.open(
                            user_id,
                            "api-websocket",
                            now_ms(),
                            3_600_000,
                            session_id,
                            True,
                        )
                    )
                except KeyError:
                    session_id = None
                    session = json.loads(
                        sessions.open(
                            user_id, "api-websocket", now_ms(), 3_600_000, None, True
                        )
                    )
                session_id = session["session_id"]
                operation = json.loads(
                    sessions.start_operation(session_id, "chat", now_ms(), 3_600_000)
                )
                if operation["outcome"] != "started":
                    await websocket.send_json({"error": "This live session is busy"})
                    continue
                session_token = int(operation["token"])

            # Process message (with live token streaming when client sets stream=true)
            message_id = str(uuid.uuid4())
            internal_id = get_internal_id(user_id)
            want_stream = bool(data.get("stream"))
            normalized_input = {
                "platform": "api",
                "external_user_id": user_id,
                "external_chat_id": user_id,
                "message_id": message_id,
                "text": message,
                "timestamp": datetime.datetime.now(datetime.timezone.utc),
                "internal_id": internal_id,
            }
            if want_stream:

                async def _ws_on_token(delta: str) -> None:
                    if delta:
                        await websocket.send_json({"type": "delta", "text": delta})

                normalized_input["on_token"] = _ws_on_token

            try:
                result = await _workflow.process_message(normalized_input)
            except BaseException:
                if sessions is not None and session_token is not None:
                    sessions.cancel_active(session_id, now_ms())
                raise
            if sessions is not None and session_token is not None:
                sessions.finish_operation(session_id, session_token, now_ms())

            # Send final verified response (backward-compatible payload + type='done')
            final_payload = {
                "text": result["text"],
                "timestamp": result["timestamp"].isoformat(),
                "model_used": result["model_used"],
                "processing_time_ms": result["processing_time_ms"],
                "session_id": session_id,
            }
            if want_stream:
                final_payload["type"] = "done"
            await websocket.send_json(final_payload)

    except WebSocketDisconnect:
        logger.info("WebSocket client disconnected")
    except Exception as e:
        logger.error(f"WebSocket error: {e}", exc_info=True)
        try:
            await websocket.send_json({"error": "Internal server error"})
            await websocket.close()
        except Exception:
            logger.debug(
                "Failed to send error message or close WebSocket", exc_info=True
            )
    finally:
        if sessions is not None and session_id is not None:
            sessions.close(session_id)
        with active_connections_lock:
            if websocket in active_connections:
                active_connections.remove(websocket)


@app.post("/transcribe")
async def transcribe_audio_api(
    file: UploadFile = File(...),
    user_id: str = None,
    language: str = "en",
    accent: str = None,
):
    """
    Transcribe audio file to text.

    Args:
        file: Audio file (mp3, wav, ogg, etc.)
        user_id: Optional user ID
        language: Language code (default: en)
        accent: Specific accent (optional)

    Returns:
        {"text": "transcribed text", "language": "detected_language"}
    """
    if not _workflow:
        raise HTTPException(status_code=500, detail="System not initialized")

    # Validate file extension
    ALLOWED_EXTENSIONS = {".mp3", ".wav", ".ogg", ".m4a", ".flac", ".opus"}
    file_ext = os.path.splitext(file.filename or "")[1].lower()

    if file_ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type. Allowed: {', '.join(ALLOWED_EXTENSIONS)}",
        )

    # Enforce file size limit (25MB)
    MAX_FILE_SIZE = 25 * 1024 * 1024  # 25 MB in bytes

    temp_path = None
    try:
        from utils.voice import transcribe_audio

        # Save uploaded file temporarily with owner-only permissions
        temp_path = _create_private_temp_file("curie_upload_", file_ext)

        # Read file in chunks and enforce size limit
        total_size = 0
        with open(temp_path, "wb") as f:
            while chunk := await file.read(8192):  # Read in 8KB chunks
                total_size += len(chunk)
                if total_size > MAX_FILE_SIZE:
                    raise HTTPException(
                        status_code=413, detail="File too large. Maximum size is 25MB"
                    )
                f.write(chunk)

        # Transcribe
        transcribed_text = await transcribe_audio(
            temp_path, language=language, accent=accent, auto_detect=True
        )

        if not transcribed_text:
            raise HTTPException(status_code=400, detail="Failed to transcribe audio")

        return {"text": transcribed_text, "language": language}

    except HTTPException:
        # Re-raise HTTP exceptions as-is
        raise
    except Exception as e:
        logger.error(f"Transcription error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Transcription failed")
    finally:
        # Clean up temporary file regardless of success or failure
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)


@app.post("/analyze-attachment")
async def analyze_attachment_api(
    file: UploadFile = File(...),
    user_id: str = Form(...),
    request: str = Form(""),
    page_start: Optional[int] = Form(None),
    page_end: Optional[int] = Form(None),
):
    """Analyze an image, readable document, or voice note through Curie's chat workflow."""
    if not _workflow:
        raise HTTPException(status_code=500, detail="System not initialized")
    suffix = _safe_upload_suffix(file.filename)
    temp_path = _create_private_temp_file("curie_media_", suffix)
    total_size = 0
    try:
        with open(temp_path, "wb") as output:
            while chunk := await file.read(8192):
                total_size += len(chunk)
                if total_size > 25 * 1024 * 1024:
                    raise HTTPException(
                        status_code=413, detail="File too large. Maximum size is 25MB"
                    )
                output.write(chunk)
        from services.media_ingestion import prepare_attachment_message

        text = await prepare_attachment_message(
            temp_path,
            file.filename or "attachment",
            request,
            content_type=file.content_type or "",
            persona=_workflow.persona,
            source="api_upload",
            page_start=page_start,
            page_end=page_end,
        )
        internal_id = get_internal_id(user_id)
        result = await _workflow.process_message(
            {
                "platform": "api",
                "external_user_id": user_id,
                "external_chat_id": user_id,
                "message_id": str(uuid.uuid4()),
                "text": text,
                "timestamp": datetime.datetime.now(datetime.timezone.utc),
                "internal_id": internal_id,
                "connector_account_id": os.getenv("CURIE_API_INSTANCE_ID", "default"),
                "attachments": [
                    {
                        "id": str(uuid.uuid4()),
                        "kind": (
                            "image"
                            if (file.content_type or "").startswith("image/")
                            else "file"
                        ),
                        "filename": file.filename or "attachment",
                        "content_type": file.content_type or "",
                        "file_size": total_size,
                        "source": "api_upload",
                    }
                ],
            }
        )
        return result
    except HTTPException:
        raise
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


@app.get("/audio/{filename}")
async def get_audio_file(filename: str):
    """
    Serve generated audio files.

    Args:
        filename: Audio filename

    Returns:
        Audio file as streaming response
    """
    from services.api_voice_runtime import required_native

    native = required_native()
    if native is not None:
        try:
            native.validate_audio_artifact_name(filename)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid filename") from exc
    # Sanitize filename to prevent path traversal and require registered generated artifact
    if not re.match(
        r"^(?:voice_|curie_reply_)[a-zA-Z0-9_\-]+\.(mp3|wav|ogg)$", filename
    ):
        raise HTTPException(status_code=400, detail="Invalid filename")

    with _voice_files_lock:
        registered = filename in _voice_files
    if not registered:
        raise HTTPException(status_code=404, detail="Audio file not found")

    temp_root = os.path.realpath(tempfile.gettempdir())
    file_path = os.path.join(temp_root, filename)

    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="Audio file not found")

    # Ensure the resolved file stays inside the system temp directory (prevent path traversal)
    real_path = os.path.realpath(file_path)
    if (
        os.path.commonpath([temp_root, real_path]) != temp_root
        or real_path == temp_root
    ):
        raise HTTPException(status_code=403, detail="Access denied")

    # Determine MIME type based on file extension
    ext = filename.rsplit(".", 1)[-1].lower()
    mime_types = {"mp3": "audio/mpeg", "wav": "audio/wav", "ogg": "audio/ogg"}
    media_type = mime_types.get(ext, "audio/mpeg")

    def iter_file():
        with open(file_path, "rb") as f:
            # Read in chunks for large files
            while chunk := f.read(8192):
                yield chunk

    return StreamingResponse(
        iter_file(),
        media_type=media_type,
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


class ClearMemoryRequest(BaseModel):
    user_id: Optional[str] = None
    username: Optional[str] = None


@app.post("/clear_memory")
async def clear_memory_api(
    req: ClearMemoryRequest,
    x_curie_setup_token: str | None = Header(None),
    authorization: str | None = Header(None),
    x_curie_api_token: str | None = Header(None),
):
    api_token = _api_auth_token()
    provided_api = _extract_request_token(
        {
            "authorization": authorization or "",
            "x-curie-api-token": x_curie_api_token or "",
        }
    )
    if not (
        api_token and provided_api and secrets.compare_digest(api_token, provided_api)
    ):
        _require_setup_token(x_curie_setup_token)
    user_id = req.user_id
    username = req.username
    internal_id = get_internal_id(user_id, username)
    if not is_master_user(internal_id):
        raise HTTPException(status_code=403, detail="Not authorized to clear memory")
    get_session_manager().reset_user_all_channels(internal_id)
    return {"status": "ok", "message": "Memory cleared."}


# ---------------------------------------------------------------------------
# WebChat UI — served at GET /  (browser-based chat client)
# ---------------------------------------------------------------------------

_WEBCHAT_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Curie AI – WebChat</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{
  background:linear-gradient(135deg,#0a0e1a 0%,#0d1b2e 60%,#0a1628 100%);
  min-height:100vh;
  font-family:'Segoe UI',system-ui,sans-serif;
  color:#e8f4ff;
  display:flex;flex-direction:column;
}
/* ── Stars background ── */
#stars{position:fixed;inset:0;pointer-events:none;z-index:0}
.star{position:absolute;border-radius:50%;background:#fff;
  animation:twinkle var(--d,3s) infinite var(--delay,0s)}
@keyframes twinkle{0%,100%{opacity:.2}50%{opacity:1}}
/* ── Layout ── */
#app{position:relative;z-index:1;display:flex;flex-direction:column;
  height:100vh;max-width:900px;margin:0 auto;width:100%;padding:0 12px}
/* ── Header ── */
header{text-align:center;padding:20px 0 12px}
header h1{
  font-size:1.8rem;font-weight:700;letter-spacing:.04em;
  background:linear-gradient(90deg,#7dd3fc,#38bdf8,#0ea5e9,#a78bfa);
  -webkit-background-clip:text;-webkit-text-fill-color:transparent;background-clip:text}
header p{color:#94a3b8;font-size:.85rem;margin-top:4px}
/* ── Connection status ── */
#status-bar{
  display:flex;align-items:center;gap:8px;justify-content:center;
  padding:6px 0;font-size:.8rem;color:#64748b}
#status-dot{width:8px;height:8px;border-radius:50%;background:#64748b;
  transition:background .3s}
#status-dot.connected{background:#22c55e;box-shadow:0 0 6px #22c55e}
#status-dot.connecting{background:#f59e0b;animation:pulse 1s infinite}
#status-dot.error{background:#ef4444}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.4}}
/* ── Messages area ── */
#messages{
  flex:1;overflow-y:auto;padding:16px 0;display:flex;flex-direction:column;gap:12px;
  scrollbar-width:thin;scrollbar-color:#1e3a5f transparent}
#messages::-webkit-scrollbar{width:4px}
#messages::-webkit-scrollbar-track{background:transparent}
#messages::-webkit-scrollbar-thumb{background:#1e3a5f;border-radius:2px}
/* ── Message bubbles ── */
.msg{display:flex;gap:10px;max-width:78%;animation:fadeUp .25s ease}
@keyframes fadeUp{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
.msg.user{align-self:flex-end;flex-direction:row-reverse}
.msg.bot{align-self:flex-start}
.avatar{
  width:32px;height:32px;border-radius:50%;flex-shrink:0;
  display:flex;align-items:center;justify-content:center;font-size:1rem}
.msg.user .avatar{background:linear-gradient(135deg,#1d4ed8,#7c3aed)}
.msg.bot  .avatar{background:linear-gradient(135deg,#0e7490,#0369a1)}
.bubble{
  padding:10px 14px;border-radius:16px;font-size:.92rem;line-height:1.5;
  max-width:100%;word-break:break-word;white-space:pre-wrap}
.msg.user .bubble{
  background:linear-gradient(135deg,#1d4ed8,#2563eb);
  border-bottom-right-radius:4px;color:#fff}
.msg.bot .bubble{
  background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.08);
  border-bottom-left-radius:4px;color:#e2eeff}
.meta{font-size:.72rem;color:#64748b;margin-top:3px;text-align:right}
.msg.bot .meta{text-align:left}
/* ── Typing indicator ── */
#typing{display:none;align-self:flex-start;padding:8px 16px;
  background:rgba(255,255,255,.05);border-radius:16px;border-bottom-left-radius:4px}
#typing span{display:inline-block;width:7px;height:7px;border-radius:50%;
  background:#38bdf8;animation:bounce .8s infinite}
#typing span:nth-child(2){animation-delay:.15s}
#typing span:nth-child(3){animation-delay:.3s}
@keyframes bounce{0%,80%,100%{transform:translateY(0)}40%{transform:translateY(-6px)}}
/* ── Input area ── */
#input-area{
  display:flex;gap:10px;padding:12px 0 20px;
  border-top:1px solid rgba(255,255,255,.06)}
#msg-input{
  flex:1;background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.1);
  border-radius:24px;padding:10px 18px;color:#e8f4ff;font-size:.95rem;
  resize:none;outline:none;transition:border-color .2s;min-height:44px;max-height:140px;
  font-family:inherit;overflow-y:auto}
#msg-input:focus{border-color:#38bdf8}
#msg-input::placeholder{color:#475569}
#send-btn{
  width:44px;height:44px;border-radius:50%;border:none;cursor:pointer;flex-shrink:0;
  background:linear-gradient(135deg,#0ea5e9,#7c3aed);
  display:flex;align-items:center;justify-content:center;
  transition:opacity .2s,transform .1s}
#send-btn:hover{opacity:.85}
#send-btn:active{transform:scale(.93)}
#send-btn svg{fill:#fff;width:20px;height:20px}
#user-id-row{
  display:flex;align-items:center;gap:8px;padding:8px 0;
  border-bottom:1px solid rgba(255,255,255,.05);margin-bottom:4px}
#user-id-row label{font-size:.78rem;color:#64748b;white-space:nowrap}
#user-id-input{
  flex:1;background:rgba(255,255,255,.04);border:1px solid rgba(255,255,255,.08);
  border-radius:8px;padding:4px 10px;color:#94a3b8;font-size:.78rem;outline:none}
</style>
</head>
<body>
<div id="stars"></div>
<div id="app">
  <header>
    <h1>✦ Curie AI</h1>
    <p>Your personal AI assistant</p>
  </header>
  <div id="user-id-row">
    <label for="user-id-input">User ID:</label>
    <input id="user-id-input" type="text" placeholder="guest" value="guest" spellcheck="false">
  </div>
  <div id="status-bar">
    <div id="status-dot" class="connecting"></div>
    <span id="status-text">Connecting…</span>
  </div>
  <div id="messages" role="log" aria-live="polite"></div>
  <div id="typing"><span></span><span></span><span></span></div>
  <div id="input-area">
    <textarea id="msg-input" rows="1" placeholder="Type a message…" autocomplete="off"></textarea>
    <button id="send-btn" title="Send">
      <svg viewBox="0 0 24 24"><path d="M2.01 21L23 12 2.01 3 2 10l15 2-15 2z"/></svg>
    </button>
  </div>
</div>
<script>
// ── Stars ──────────────────────────────────────────────────────────────────
(function(){
  const c=document.getElementById('stars');
  for(let i=0;i<80;i++){
    const s=document.createElement('div');
    s.className='star';
    const sz=Math.random()*2+.5;
    s.style.cssText=`left:${Math.random()*100}%;top:${Math.random()*100}%;
      width:${sz}px;height:${sz}px;--d:${(Math.random()*4+2).toFixed(1)}s;
      --delay:-${(Math.random()*4).toFixed(1)}s`;
    c.appendChild(s);
  }
})();

// ── WebSocket chat ──────────────────────────────────────────────────────────
const proto   = location.protocol==='https:'?'wss':'ws';
const wsUrl   = proto+'://'+location.host+'/ws/chat';
const messages= document.getElementById('messages');
const typing  = document.getElementById('typing');
const input   = document.getElementById('msg-input');
const sendBtn = document.getElementById('send-btn');
const dot     = document.getElementById('status-dot');
const statusTxt=document.getElementById('status-text');
const userIdEl= document.getElementById('user-id-input');

let ws, reconnectTimer, activeStreamBubble=null, activeStreamMeta=null;

function setStatus(s,text){
  dot.className=s; statusTxt.textContent=text;
}

function connect(){
  setStatus('connecting','Connecting…');
  ws=new WebSocket(wsUrl);
  ws.onopen=()=>{ setStatus('connected','Connected'); };
  ws.onclose=()=>{
    activeStreamBubble=null; activeStreamMeta=null;
    setStatus('error','Disconnected – retrying in 3 s…');
    reconnectTimer=setTimeout(connect,3000);
  };
  ws.onerror=()=>setStatus('error','Connection error');
  ws.onmessage=(evt)=>{
    const d=JSON.parse(evt.data);
    if(d.error){
      typing.style.display='none';
      activeStreamBubble=null; activeStreamMeta=null;
      appendMsg('bot','⚠ '+d.error,'');
      return;
    }
    if(d.type==='delta' && typeof d.text==='string'){
      typing.style.display='none';
      if(!activeStreamBubble){
        const created=appendMsg('bot','','streaming…');
        activeStreamBubble=created.bub;
        activeStreamMeta=created.meta;
      }
      activeStreamBubble.textContent+=d.text;
      scrollDown();
      return;
    }
    typing.style.display='none';
    const ms=d.processing_time_ms?`${d.processing_time_ms.toFixed(0)} ms`:'';
    if(activeStreamBubble){
      activeStreamBubble.textContent=d.text;
      if(activeStreamMeta){
        activeStreamMeta.textContent=ms||new Date().toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'});
      }
      activeStreamBubble=null; activeStreamMeta=null;
    } else {
      appendMsg('bot',d.text,ms);
    }
    scrollDown();
  };
}

function appendMsg(role,text,meta){
  const wrap=document.createElement('div');
  wrap.className='msg '+role;
  const av=document.createElement('div'); av.className='avatar';
  av.textContent=role==='user'?'🧑':'🤖';
  const bub=document.createElement('div'); bub.className='bubble';
  bub.textContent=text;
  const m=document.createElement('div'); m.className='meta';
  m.textContent=meta||new Date().toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'});
  wrap.appendChild(av);
  const inner=document.createElement('div');
  inner.appendChild(bub); inner.appendChild(m);
  wrap.appendChild(inner);
  messages.appendChild(wrap);
  scrollDown();
  return {bub,meta:m};
}

function scrollDown(){
  messages.scrollTop=messages.scrollHeight;
}

function sendMessage(){
  const text=input.value.trim();
  if(!text||!ws||ws.readyState!==1) return;
  const uid=userIdEl.value.trim()||'guest';
  activeStreamBubble=null; activeStreamMeta=null;
  appendMsg('user',text,'');
  input.value=''; input.style.height='';
  typing.style.display='flex';
  scrollDown();
  ws.send(JSON.stringify({user_id:uid,message:text,stream:true}));
}

sendBtn.addEventListener('click',sendMessage);
input.addEventListener('keydown',(e)=>{
  if(e.key==='Enter'&&!e.shiftKey){ e.preventDefault(); sendMessage(); }
});
input.addEventListener('input',()=>{
  input.style.height='auto';
  input.style.height=Math.min(input.scrollHeight,140)+'px';
});

// Greeting
appendMsg('bot','👋 Hello! I\'m Curie. How can I help you today?','');
connect();
</script>
</body>
</html>"""


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def webchat_ui():
    """Serve the browser-based WebChat UI."""
    return HTMLResponse(content=_WEBCHAT_HTML)
