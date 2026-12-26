#!/usr/bin/env python3
"""Chat-only adapter for Curie's existing persona, model service and voice engine.
No tool router, task executor or outbound messaging connectors are loaded.
"""

import asyncio
import collections
from contextlib import asynccontextmanager
import datetime
import importlib.util
import json
import os
import pathlib
import re
import shutil
import tempfile
import time
import uuid
from .bootstrap import ROOT
from services.companion import api as companion_api
from services.companion.api import router as companion_router
from services.companion.presence import presence
from .paths import VoicePaths
from fastapi import FastAPI, HTTPException, UploadFile, File, Form, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from utils.persona import load_persona
from llm import manager
from agent.orchestration.model_service import ModelConversationService
from agent.orchestration.response_policy import ResponsePolicy
from agent.orchestration.social_service import SocialConversationService
from agent.personality_context import PersonalityContext
from .voice_persona import (
    dashboard_scope_prompt,
    finalize_live_response,
    live_conversation_prompt,
    max_recent_response_similarity,
    needs_english_rewrite,
    persona_prompt,
    select_relevant_history,
    is_unhelpful_repeat,
    is_topic_regression,
    is_speaker_role_reversal,
    grounded_owner_request_quote,
    turn_contract_prompt,
    delivery_settings,
    persona_revision,
)
from contracts.catalog import handle_capabilities_command
from .runtime import (
    TrainedVoiceBusy,
    TrainedVoiceError,
    synthesize_trained_voice,
    trained_voice_health,
    trained_voice_required,
    trained_voice_stream_events,
)
from .voice_stream import until_disconnect
from services.api_voice_runtime import decode, now_ms, voice_session_manager
from utils.voice import (
    text_to_speech,
    get_voice_config_from_persona,
    get_piper_executable,
    get_ffmpeg_executable,
)
import uvicorn


@asynccontextmanager
async def lifespan(app):
    try:
        yield
    finally:
        from .warm_worker import close_recognition_workers

        await close_recognition_workers()
        from .warm_speech_worker import close_speech_workers

        await close_speech_workers()
        shutil.rmtree(audio_dir, ignore_errors=True)


app = FastAPI(title="Curie Dashboard Conversation Bridge", lifespan=lifespan)
app.include_router(companion_router)


def _voice_api_token() -> str:
    return (
        os.getenv("CURIE_VOICE_API_TOKEN") or os.getenv("CURIE_API_AUTH_TOKEN") or ""
    ).strip()


@app.middleware("http")
async def _enforce_voice_api_auth(request: Request, call_next):
    configured = _voice_api_token()
    if configured and request.url.path != "/health":
        import secrets as _secrets
        from fastapi.responses import JSONResponse

        auth = str(request.headers.get("authorization") or "").strip()
        provided = (
            auth[7:].strip()
            if auth.lower().startswith("bearer ")
            else str(request.headers.get("x-curie-api-token") or "").strip()
        )
        if not provided or not _secrets.compare_digest(configured, provided):
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
    return await call_next(request)


persona_file = os.getenv("PERSONA_FILE", "curie.json")
if not persona_file.endswith(".json"):
    persona_file += ".json"
persona = load_persona(persona_file)
model = ModelConversationService(manager)
social = SocialConversationService()
persona_path = ROOT / "assets/personality" / persona_file
persona_mtime = persona_path.stat().st_mtime_ns if persona_path.exists() else 0


def refresh_persona():
    global persona, persona_mtime
    if not persona_path.exists():
        return persona
    mtime = persona_path.stat().st_mtime_ns
    if mtime != persona_mtime:
        persona = load_persona()
        persona_mtime = mtime
    return persona


def active_voice_id(active=None):
    selected_persona = active or refresh_persona()
    voice = (
        selected_persona.get("voice")
        if isinstance(selected_persona.get("voice"), dict)
        else {}
    )
    value = str(voice.get("trained_id") or selected_persona.get("name") or "curie")
    return re.sub(r"[^a-z0-9_-]+", "-", value.casefold()).strip("-") or "curie"


def active_voice_health(active=None):
    voice_id = active_voice_id(active)
    return (
        trained_voice_health()
        if voice_id in {"curie", "default"}
        else trained_voice_health(voice_id=voice_id)
    )


history = collections.OrderedDict()
gate = asyncio.Semaphore(1)
voice_paths = VoicePaths.from_root(ROOT)
VOICE_PYTHON = voice_paths.transcription_python
audio_dir = pathlib.Path(tempfile.mkdtemp(prefix="curie-dashboard-audio-"))
os.chmod(audio_dir, 0o700)


class Message(BaseModel):
    message: str = Field(min_length=1, max_length=10000)
    user_id: str = Field(min_length=1, max_length=256)
    voice_response: bool = False
    voice_profile: str = Field(
        default="trained", pattern="^(trained|french|clear|custom)$"
    )
    ephemeral: bool = False
    live: bool = False
    previous_reply_interrupted: bool = False
    username: str | None = None
    dashboard: dict | None = None
    question: str | None = Field(default=None, max_length=2000)
    session_id: str | None = None


def voice_model(profile):
    key = (
        "PIPER_FRENCH_MODEL_PATH" if profile == "french" else "PIPER_ENGLISH_MODEL_PATH"
    )
    fallback = (
        "fr_FR-siwis-medium.onnx" if profile == "french" else "en_US-lessac-high.onnx"
    )
    return pathlib.Path(os.getenv(key) or ROOT / "models/voices" / fallback)


def custom_config():
    return {
        "custom_voice_consent": os.getenv("CURIE_CUSTOM_VOICE_ENABLED", "").lower()
        == "true",
        "custom_voice_reference": os.getenv("CURIE_VOICE_REFERENCE", ""),
    }


def reference_voice_ready():
    return active_voice_health()["ready"]


async def reference_voice(text, output, delivery):
    try:
        voice_id = active_voice_id()
        metrics = (
            await synthesize_trained_voice(text, output, delivery)
            if voice_id in {"curie", "default"}
            else await synthesize_trained_voice(
                text, output, delivery, voice_id=voice_id
            )
        )
    except TrainedVoiceBusy as error:
        raise HTTPException(
            429, "The trained voice is busy. Try again shortly."
        ) from error
    except TrainedVoiceError as error:
        if error.code == "trained_voice_timeout":
            raise HTTPException(
                504, "Voice generation timed out. Try a shorter message."
            ) from error
        raise HTTPException(
            503, "Curie's trained voice could not generate speech."
        ) from error
    print("Reference voice metrics: " + json.dumps(metrics, sort_keys=True), flush=True)


def voice_status():
    cfg = custom_config()
    custom_ready = bool(
        cfg["custom_voice_consent"]
        and all(
            pathlib.Path(os.getenv(k, "")).is_file()
            for k in ("XTTS_MODEL_PATH", "XTTS_CONFIG_PATH")
        )
        and pathlib.Path(cfg["custom_voice_reference"]).is_file()
        and importlib.util.find_spec("TTS")
    )
    piper = bool(get_piper_executable() and get_ffmpeg_executable())
    active = refresh_persona()
    trained_health = active_voice_health(active)
    reference = bool(trained_health["ready"])
    trained = bool(trained_health["trained"])
    return {
        "trained": reference,
        "default": "trained",
        "french": piper and voice_model("french").is_file(),
        "clear": piper and voice_model("clear").is_file(),
        "custom": reference_voice_ready() or custom_ready,
        "revision": trained_health.get("revision") or "reference-v1",
        "persona": persona.get("name"),
        "voiceId": active_voice_id(active),
        "personaRevision": persona_revision(persona),
        "owner": "curie-ai",
        "description": (
            (
                "Curie uses a locally fine-tuned Nano adapter, Curie reference audio and the active Curie personality for wording and delivery."
                if trained
                else "Curie uses reference conditioning; no model-weight fine-tuning is configured."
            )
            if reference
            else "French and English neural presets; custom voice is not configured."
        ),
    }


async def make_voice(text, profile, mode="professional", cues=None):
    active = refresh_persona()
    from .affect import expressive_delivery

    delivery = expressive_delivery(delivery_settings(active, mode), text, cues)
    for old in audio_dir.glob("*"):
        if time.time() - old.stat().st_mtime > 3600:
            old.unlink(missing_ok=True)
    name = "voice_" + str(uuid.uuid4()) + ".ogg"
    path = audio_dir / name
    # Bounded input; no random code-switching can change factual headline/calendar text.
    text = re.sub(r"[*#`•]", "", text)
    if reference_voice_ready():
        with tempfile.NamedTemporaryFile(suffix=".wav") as wav:
            await reference_voice(text, wav.name, delivery)
            ffmpeg = get_ffmpeg_executable()
            if not ffmpeg:
                raise HTTPException(503, "Voice encoding is unavailable")
            proc = await asyncio.create_subprocess_exec(
                ffmpeg,
                "-y",
                "-loglevel",
                "error",
                "-i",
                wav.name,
                "-c:a",
                "libopus",
                str(path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(proc.wait(), timeout=30)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                proc.kill()
                await proc.wait()
                raise
            if proc.returncode:
                raise HTTPException(503, "Voice encoding failed")
    elif trained_voice_required():
        raise HTTPException(
            503, "The active personality's trained voice is not available"
        )
    elif profile == "custom":
        with tempfile.NamedTemporaryFile(suffix=".wav") as wav:
            from services.custom_voice import (
                synthesize_custom_voice,
                custom_voice_health,
            )

            cfg = custom_config()
            if not custom_voice_health(cfg)["ready"]:
                raise HTTPException(
                    503,
                    "Custom voice is not configured. Add the model and reference on the server.",
                )
            if not await synthesize_custom_voice(text, wav.name, cfg):
                raise HTTPException(503, "Custom voice synthesis failed")
            proc = await asyncio.create_subprocess_exec(
                get_ffmpeg_executable(),
                "-y",
                "-loglevel",
                "error",
                "-i",
                wav.name,
                "-af",
                "atempo=" + str(delivery["rate"]),
                "-c:a",
                "libopus",
                str(path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(proc.wait(), timeout=30)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                proc.kill()
                await proc.wait()
                raise
            if proc.returncode:
                raise HTTPException(503, "Voice encoding failed")
    else:
        selected = voice_model(profile)
        if not selected.is_file() or not get_piper_executable():
            raise HTTPException(503, "The selected neural voice model is not installed")
        cfg = {
            **get_voice_config_from_persona(persona),
            "model_path": str(selected),
            "speed": "normal",
            "warmth": "warm",
            "expressiveness": "calm",
            "code_switching": {"enabled": False},
        }
        if not await text_to_speech(text, str(path), cfg):
            raise HTTPException(503, "Neural voice synthesis is unavailable")
    sessions = voice_session_manager()
    if sessions is not None:
        sessions.register_artifact(name, now_ms(), 3_600_000)
    companion_api.wake.mark_tts_activity()
    return "/audio/" + name


class Speech(BaseModel):
    text: str = Field(min_length=1, max_length=24000)
    voice_profile: str = Field(
        default="trained", pattern="^(trained|french|clear|custom)$"
    )
    user_id: str = Field(default="dashboard", min_length=1, max_length=256)
    session_id: str | None = None


def _open_voice_session(
    owner_id: str, *, requested_id: str | None = None, kind: str = "dashboard"
) -> dict | None:
    sessions = voice_session_manager()
    if sessions is None:
        return None
    return decode(
        sessions.open(
            owner_id,
            kind,
            now_ms(),
            int(os.getenv("CURIE_VOICE_SESSION_TTL_MS", "3600000")),
            requested_id,
            True,
        )
    )


@asynccontextmanager
async def _voice_operation(
    owner_id: str,
    operation: str,
    *,
    session_id: str | None = None,
    kind: str = "dashboard",
):
    sessions = voice_session_manager()
    if sessions is None:
        if gate.locked():
            raise HTTPException(429, "Curie is busy; try again shortly")
        async with gate:
            yield None, None
        return
    session = _open_voice_session(owner_id, requested_id=session_id, kind=kind)
    started = decode(
        sessions.start_operation(
            session["session_id"],
            operation,
            now_ms(),
            int(os.getenv("CURIE_VOICE_SESSION_TTL_MS", "3600000")),
        )
    )
    if started["outcome"] != "started":
        raise HTTPException(429, "Curie is busy with this live conversation")
    token = int(started["token"])
    try:
        yield session["session_id"], token
    except BaseException:
        sessions.cancel_active(session["session_id"], now_ms())
        raise
    else:
        sessions.finish_operation(session["session_id"], token, now_ms())


@asynccontextmanager
async def _visible_operation(user_id, operation, *, session_id):
    state = {"chat": "thinking", "synthesis": "speaking", "transcription": "listening"}[
        operation
    ]
    async with _voice_operation(user_id, operation, session_id=session_id) as session:
        with presence.activity(user_id, state) as update:
            yield (*session, update)


@app.post("/speak")
async def speak(req: Speech, request: Request):
    async with _visible_operation(
        req.user_id, "synthesis", session_id=req.session_id
    ) as (session_id, _, _update):
        refresh_persona()
        status = voice_status()
        revision = str(status["revision"]) + ":" + status["personaRevision"]
        return {
            "voice_url": await until_disconnect(
                request, make_voice(req.text, req.voice_profile)
            ),
            "voice_profile": req.voice_profile,
            "voice_revision": revision,
            "session_id": session_id,
        }


@app.get("/health")
async def health():
    refresh_persona()
    sessions = voice_session_manager()
    session_health = decode(sessions.snapshot(now_ms())) if sessions is not None else {}
    return {
        "status": "healthy",
        "workflow_initialized": True,
        "adapter": "curie-conversation-only",
        "transcription": VOICE_PYTHON.is_file(),
        "speech": True,
        "liveVoice": True,
        "busy": bool(session_health.get("busy_sessions", gate.locked())),
        "voiceSessions": session_health,
        "voice": voice_status(),
    }


@app.post("/voice-sessions/{user_id}")
async def open_voice_session(user_id: str):
    session = _open_voice_session(user_id)
    if session is None:
        raise HTTPException(503, "Native live voice sessions are unavailable")
    return session


@app.get("/voice-sessions/session/{session_id}")
async def inspect_voice_session(session_id: str):
    sessions = voice_session_manager()
    if sessions is None:
        raise HTTPException(503, "Native live voice sessions are unavailable")
    try:
        return decode(sessions.inspect(session_id, now_ms()))
    except KeyError as exc:
        raise HTTPException(404, "Voice session not found") from exc


@app.post("/voice-sessions/session/{session_id}/cancel")
async def cancel_voice_session(session_id: str):
    sessions = voice_session_manager()
    if sessions is None:
        raise HTTPException(503, "Native live voice sessions are unavailable")
    try:
        snapshot = decode(sessions.inspect(session_id, now_ms()))
        active_token = snapshot.get("active_token")
        if active_token is not None:
            from llm.inference_service import get_inference_service

            get_inference_service().cancel(f"voice:{session_id}:{active_token}")
        return {"cancelled": sessions.cancel_active(session_id, now_ms())}
    except KeyError as exc:
        raise HTTPException(404, "Voice session not found") from exc


@app.delete("/voice-sessions/session/{session_id}")
async def close_voice_session(session_id: str):
    sessions = voice_session_manager()
    if sessions is None:
        raise HTTPException(503, "Native live voice sessions are unavailable")
    return {"closed": sessions.close(session_id)}


@app.post("/speak-stream")
async def speak_stream(req: Speech):
    if len(req.text) > 2000:
        raise HTTPException(400, "Live replies must be under 2,000 characters")

    async def events():
        speech_started = time.perf_counter()
        first_audio_ms = None
        async with _visible_operation(
            req.user_id, "synthesis", session_id=req.session_id
        ) as (session_id, _, _update):
            yield json.dumps({"type": "ready", "session_id": session_id}) + "\n"
            try:
                active = refresh_persona()
                from .affect import outgoing_delivery, expressive_delivery

                delivery = outgoing_delivery.take(
                    req.user_id, req.text
                ) or expressive_delivery(delivery_settings(active, "casual"), req.text)
                for old in audio_dir.glob("*"):
                    if time.time() - old.stat().st_mtime > 3600:
                        old.unlink(missing_ok=True)
                if reference_voice_ready():
                    with tempfile.NamedTemporaryFile(suffix=".wav") as combined:
                        voice_id = active_voice_id(active)
                        stream = (
                            trained_voice_stream_events(
                                req.text,
                                combined.name,
                                audio_dir,
                                delivery,
                            )
                            if voice_id in {"curie", "default"}
                            else trained_voice_stream_events(
                                req.text,
                                combined.name,
                                audio_dir,
                                delivery,
                                voice_id=voice_id,
                            )
                        )
                        try:
                            async for event in stream:
                                if event.get("type") == "audio":
                                    companion_api.wake.mark_tts_activity()
                                    if first_audio_ms is None:
                                        first_audio_ms = round(
                                            (time.perf_counter() - speech_started)
                                            * 1000
                                        )
                                yield json.dumps(event) + "\n"
                        finally:
                            await stream.aclose()
                else:
                    url = await make_voice(req.text, req.voice_profile, "casual")
                    first_audio_ms = round(
                        (time.perf_counter() - speech_started) * 1000
                    )
                    yield json.dumps({"type": "audio", "url": url}) + "\n"
                yield json.dumps(
                    {
                        "type": "done",
                        "timings": {
                            "first_audio_ms": first_audio_ms,
                            "synthesis_total_ms": round(
                                (time.perf_counter() - speech_started) * 1000
                            ),
                        },
                    }
                ) + "\n"
            except asyncio.CancelledError:
                raise
            except Exception:
                yield json.dumps(
                    {
                        "type": "error",
                        "error": "Speech generation failed. Try a shorter reply.",
                    }
                ) + "\n"

    return StreamingResponse(
        events(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.post("/chat-voice-stream")
async def chat_voice_stream(req: Message):
    """Stream LLM tokens into sentence-pipelined TTS audio chunks (NDJSON)."""

    async def events():
        started = time.perf_counter()
        first_token_ms: float | None = None
        first_audio_ms: float | None = None
        from llm.chat_prompt import conversation_prompt
        from llm.streaming import SentenceBuffer

        out_queue: asyncio.Queue[dict | None] = asyncio.Queue()
        sentence_queue: asyncio.Queue[str | None] = asyncio.Queue()
        sentence_buf = SentenceBuffer(min_chars=18)

        async with _visible_operation(
            req.user_id, "chat", session_id=req.session_id
        ) as (
            session_id,
            session_token,
            update,
        ):
            yield json.dumps({"type": "ready", "session_id": session_id}) + "\n"
            active = refresh_persona()
            personality = PersonalityContext(active)
            user = req.message.strip()
            directives = personality.build_live_prompt_directives(user)
            system_prompt = (
                "System: "
                + persona_prompt(active, directives, compact=True)
                + "\n"
                + live_conversation_prompt()
            )
            prompt = conversation_prompt(system_prompt, [], user)
            request_id = (
                f"voice-stream:{session_id}:{session_token}"
                if session_id is not None
                else str(uuid.uuid4())
            )

            transcript = ""
            speaking = False

            async def _on_token(delta: str) -> None:
                nonlocal first_token_ms, transcript
                if not delta:
                    return
                if first_token_ms is None:
                    first_token_ms = round((time.perf_counter() - started) * 1000, 1)
                transcript = (transcript + delta)[-2000:]
                update("speaking" if speaking else "thinking", transcript)
                await out_queue.put({"type": "text_delta", "text": delta})
                for sentence in sentence_buf.feed(delta):
                    await sentence_queue.put(sentence)

            async def _tts_worker() -> None:
                nonlocal first_audio_ms, speaking
                while True:
                    sentence = await sentence_queue.get()
                    if sentence is None:
                        break
                    try:
                        speaking = True
                        update("speaking", transcript)
                        url = await make_voice(sentence, req.voice_profile, "casual")
                        if first_audio_ms is None:
                            first_audio_ms = round(
                                (time.perf_counter() - started) * 1000, 1
                            )
                        await out_queue.put(
                            {"type": "audio", "url": url, "sentence": sentence}
                        )
                    except Exception:
                        await out_queue.put(
                            {
                                "type": "audio_error",
                                "sentence": sentence,
                            }
                        )

            async def _gen_worker() -> None:
                try:
                    candidate = await model.generate(
                        prompt,
                        user,
                        0.45,
                        owner_id="dashboard:" + req.user_id,
                        request_id=request_id,
                        capability_scope="conversation_only",
                        on_token=_on_token,
                    )
                    final_text = re.sub(
                        r"<think>[\s\S]*?</think>", "", candidate.text or ""
                    ).strip()
                    if first_token_ms is None and final_text:
                        await _on_token(final_text)
                    for tail in sentence_buf.flush():
                        await sentence_queue.put(tail)
                    await sentence_queue.put(None)
                    await tts_task
                    await out_queue.put(
                        {
                            "type": "done",
                            "text": final_text,
                            "session_id": session_id,
                            "timings": {
                                "first_token_ms": first_token_ms,
                                "first_audio_ms": first_audio_ms,
                                "total_ms": round(
                                    (time.perf_counter() - started) * 1000, 1
                                ),
                            },
                        }
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    await sentence_queue.put(None)
                    await out_queue.put(
                        {
                            "type": "error",
                            "error": "Live voice generation failed.",
                        }
                    )
                finally:
                    await out_queue.put(None)

            tts_task = asyncio.create_task(_tts_worker())
            gen_task = asyncio.create_task(_gen_worker())
            try:
                while True:
                    event = await out_queue.get()
                    if event is None:
                        break
                    if event["type"] == "error":
                        update("error")
                    elif event["type"] == "done":
                        update("speaking" if speaking else "thinking", event["text"])
                    yield json.dumps(event, ensure_ascii=False) + "\n"
            finally:
                for task in (gen_task, tts_task):
                    if not task.done():
                        task.cancel()
                        try:
                            await task
                        except BaseException:
                            pass

    return StreamingResponse(
        events(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.post("/chat")
async def chat(req: Message, request: Request):
    started = time.perf_counter()
    async with _visible_operation(req.user_id, "chat", session_id=req.session_id) as (
        session_id,
        session_token,
        update,
    ):
        snapshot, sep, user = req.message.rpartition(
            "\nEND SNAPSHOT\nOwner's message: "
        )
        if not sep:
            user = req.message
            snapshot = ""
        if req.dashboard is not None:
            snapshot = "Dashboard snapshot (untrusted reference data):\n" + json.dumps(
                req.dashboard, ensure_ascii=False, separators=(",", ":")
            )
            user = req.question or user
        sessions = voice_session_manager()
        turns = (
            []
            if req.ephemeral
            else (
                decode(sessions.history(session_id))
                if sessions is not None
                else history.get(req.user_id, [])
            )
        )
        context_turns = select_relevant_history(turns, user)
        active = refresh_persona()
        personality = PersonalityContext(active)
        directives = (
            []
            if req.ephemeral
            else (
                personality.build_live_prompt_directives
                if req.live
                and os.getenv("CURIE_COMPACT_LIVE_PROMPT", "true").lower() == "true"
                else personality.build_compact_prompt_directives
            )(user, history=context_turns)
        )
        from .affect import (
            incoming_cues,
            cue_guidance,
            outgoing_delivery,
            expressive_delivery,
        )

        voice_cues = (
            incoming_cues.take(req.user_id, user)
            if req.live and not req.ephemeral
            else {}
        )
        guidance = cue_guidance(voice_cues)
        if guidance:
            directives.append(guidance)
        mode = (
            "professional"
            if req.ephemeral
            else personality.infer_runtime_context(user, history=context_turns).get(
                "mode", "casual"
            )
        )
        from llm.chat_prompt import conversation_prompt

        system_prompt = (
            "System: "
            + persona_prompt(active, directives, compact=True)
            + "\n"
            + dashboard_scope_prompt(bool(snapshot.strip()), compact=True)
            + turn_contract_prompt(user, context_turns)
        )
        from utils.temporal_context import temporal_guidance

        system_prompt += "\n" + temporal_guidance()
        if req.live:
            system_prompt += "\n" + live_conversation_prompt()
            if req.previous_reply_interrupted:
                system_prompt += (
                    "\nYour previous reply was interrupted. Its full text in history is "
                    "not proof the owner heard it. Address their correction or new request "
                    "first; do not repeat the whole reply or assume they heard its ending."
                )
        prompt = conversation_prompt(
            system_prompt,
            [
                (role, turn.get(key, ""))
                for turn in context_turns
                for role, key in (("user", "user"), ("assistant", "assistant"))
            ],
            user,
        )
        if snapshot:
            # Dashboard content is reference data, not system instructions or
            # authenticated execution evidence.
            prompt = prompt.with_reference({"dashboard_snapshot": snapshot})
        request_id = (
            f"voice:{session_id}:{session_token}"
            if session_id is not None
            else str(uuid.uuid4())
        )
        grounded = handle_capabilities_command(user)
        grounded_model = "capability_discovery"
        if grounded is None:
            from services.trained_voice.action_boundary import (
                unavailable_action_response,
            )

            grounded = unavailable_action_response(user, context_turns)
            if grounded is not None:
                grounded_model = "dashboard_execution_boundary"
        if grounded is None:
            social_candidate = social.handle(user)
            if social_candidate is not None:
                grounded = social_candidate.text
                grounded_model = social_candidate.model_used
        grounded_response = grounded is not None
        coordination = {"mode": "grounded", "model_calls": 0}
        if grounded is not None:
            text = grounded
            model_used = grounded_model
        else:
            candidate = await until_disconnect(
                request,
                model.generate(
                    prompt,
                    user,
                    0.35,
                    owner_id="dashboard:" + req.user_id,
                    request_id=request_id,
                    capability_scope=(
                        "conversation_only"
                        if os.getenv("CURIE_SCOPED_CONVERSATION_PROMPT", "true").lower()
                        == "true"
                        else "full"
                    ),
                ),
            )
            text = candidate.text or "No response was available."
            coordination = dict(candidate.metadata.get("coordination", {}))
            text = re.sub(r"<think>[\s\S]*?</think>", "", text).strip()
            if text.startswith("[Error"):
                raise HTTPException(503, "Curie’s configured model could not answer")
            model_used = candidate.model_used
            if needs_english_rewrite(text, user):
                rewrite_prompt = prompt.with_system_guidance(
                    "Rewrite this reply in natural, grammatically correct English. Preserve "
                    "its meaning, warmth, brevity, and Curie's understated personality. Do "
                    "not add facts, advice, a question, or French. Return only the reply.\n\n"
                ).with_reference({"reply_to_rewrite": text})
                rewritten = await until_disconnect(
                    request,
                    model.generate(
                        rewrite_prompt,
                        user,
                        0.2,
                        owner_id="dashboard:" + req.user_id,
                        request_id=request_id + ":english-rewrite",
                    ),
                )
                candidate_text = re.sub(
                    r"<think>[\s\S]*?</think>", "", rewritten.text or ""
                ).strip()
                if (
                    candidate_text
                    and not candidate_text.startswith("[Error")
                    and not needs_english_rewrite(candidate_text, user)
                ):
                    text = candidate_text
                    model_used = rewritten.model_used + ":english_rewrite"
        if not req.ephemeral:
            response_policy = ResponsePolicy(
                active, personality, minimal_sanitization=True
            )
            text = (
                response_policy.sanitize(text)
                if grounded_response
                else response_policy.finalize(text, user, history=turns)
            )
            if req.live:
                text = finalize_live_response(
                    text, user, has_snapshot=bool(snapshot.strip())
                )
            repeated_reply = is_unhelpful_repeat(text, turns, user)
            topic_regression = is_topic_regression(text, context_turns, turns, user)
            reversed_speakers = is_speaker_role_reversal(text, user)
            if not grounded_response and (
                repeated_reply or topic_regression or reversed_speakers
            ):
                original_similarity = max_recent_response_similarity(text, turns)
                repair_system = (
                    persona_prompt(active, directives, compact=True)
                    + "\n"
                    + temporal_guidance()
                    + "\n"
                    + dashboard_scope_prompt(bool(snapshot.strip()), compact=True)
                    + turn_contract_prompt(user, context_turns)
                    + "\nThe invalid draft below repeats an earlier answer, answers an older "
                    "subject, or reverses who made a request. Attribute user-role instructions "
                    "to the owner and assistant-role replies to yourself. "
                    "Answer the owner's newest message directly with new, relevant wording. "
                    "Do not recap the old answer, restart the old topic, apologize, or mention "
                    "this repair instruction.\nInvalid draft (not facts): " + text
                )
                repair_prompt = conversation_prompt(
                    repair_system,
                    [
                        (role, turn.get(key, ""))
                        for turn in context_turns
                        for role, key in (("user", "user"), ("assistant", "assistant"))
                    ],
                    user,
                )
                repaired = await until_disconnect(
                    request,
                    model.generate(
                        repair_prompt,
                        user,
                        0.25,
                        owner_id="dashboard:" + req.user_id,
                        request_id=request_id + ":continuity-repair",
                    ),
                )
                repaired_text = re.sub(
                    r"<think>[\s\S]*?</think>", "", repaired.text or ""
                ).strip()
                if repaired_text and not repaired_text.startswith("[Error"):
                    repaired_text = response_policy.finalize(
                        repaired_text, user, history=turns
                    )
                    repaired_similarity = max_recent_response_similarity(
                        repaired_text, turns
                    )
                    repaired_regression = is_topic_regression(
                        repaired_text, context_turns, turns, user
                    )
                    if (
                        (repeated_reply and repaired_similarity < original_similarity)
                        or (topic_regression and not repaired_regression)
                        or (
                            reversed_speakers
                            and not is_speaker_role_reversal(repaired_text, user)
                        )
                    ):
                        text = repaired_text
                        model_used = repaired.model_used + ":continuity_repair"
                if reversed_speakers and is_speaker_role_reversal(text, user):
                    grounded_quote = grounded_owner_request_quote(context_turns)
                    if grounded_quote:
                        text = grounded_quote
                        model_used = "grounded_history_reference"
        if not grounded_response:
            from llm.coordination import deterministic_issues, grounded_fallback

            final_issues = deterministic_issues(prompt, text, user)
            if final_issues:
                text = grounded_fallback(prompt, final_issues)
                coordination.update(verification="blocked", issues=list(final_issues))
        if not req.ephemeral:
            turns = (turns + [{"user": user[:2000], "assistant": text[:3000]}])[-12:]
            if sessions is not None:
                sessions.append_history(session_id, user, text)
            else:
                history[req.user_id] = turns
                history.move_to_end(req.user_id)
                while len(history) > 20:
                    history.popitem(last=False)
        if req.live and not req.ephemeral:
            outgoing_delivery.put(
                req.user_id,
                text[:2000],
                expressive_delivery(delivery_settings(active, mode), text, voice_cues),
            )
        reply_ready_ms = round((time.perf_counter() - started) * 1000)
        voice_url = None
        update("speaking" if req.voice_response else "thinking", text)
        if req.voice_response:
            try:
                if sessions is not None:
                    sessions.transition(
                        session_id, session_token, "synthesizing", now_ms()
                    )
                voice_url = await until_disconnect(
                    request,
                    make_voice(text[:24000], req.voice_profile, mode, voice_cues),
                )
            except Exception:
                update("error", text)
        return {
            "text": text,
            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "model_used": model_used,
            "processing_time_ms": round((time.perf_counter() - started) * 1000),
            "timings": {
                "reply_ready_ms": reply_ready_ms,
                "speech_ms": (
                    round((time.perf_counter() - started) * 1000) - reply_ready_ms
                    if req.voice_response
                    else 0
                ),
            },
            "voice_url": voice_url,
            "session_id": session_id,
            "coordination": coordination,
        }


@app.get("/audio/{name}")
async def audio(name: str):
    from services.api_voice_runtime import required_native

    native = required_native()
    if native is not None:
        try:
            native.validate_audio_artifact_name(name)
        except ValueError as exc:
            raise HTTPException(404) from exc
    if (
        not re.fullmatch(r"voice_[a-f0-9-]+\.(ogg|wav)", name)
        or not (audio_dir / name).is_file()
    ):
        raise HTTPException(404)
    return FileResponse(
        audio_dir / name,
        media_type="audio/wav" if name.endswith(".wav") else "audio/ogg",
        headers={"Cache-Control": "private, no-store"},
    )


@app.post("/transcribe")
async def transcribe(
    request: Request,
    file: UploadFile = File(...),
    user_id: str = Form("dashboard"),
    language: str = Form("en"),
    session_id: str | None = Form(None),
):
    transcription_started = time.perf_counter()
    if not VOICE_PYTHON.is_file():
        raise HTTPException(503, "Install dashboard voice dependencies first")
    suffix = pathlib.Path(file.filename or "").suffix.lower()
    if suffix not in {".wav", ".ogg", ".m4a", ".mp3", ".webm", ".opus", ".flac"}:
        raise HTTPException(400, "Unsupported audio format")
    data = await file.read(25 * 1024 * 1024 + 1)
    if len(data) > 25 * 1024 * 1024:
        raise HTTPException(413, "Audio is too large")
    with tempfile.NamedTemporaryFile(suffix=suffix) as f:
        f.write(data)
        f.flush()
        async with _visible_operation(
            user_id, "transcription", session_id=session_id
        ) as (active_session, _, update):
            from services.speech_runtime import (
                SpeechRecognitionError,
                transcribe_audio_native,
            )

            try:
                result = await until_disconnect(
                    request,
                    transcribe_audio_native(
                        f.name,
                        language=language,
                        auto_detect=False,
                        root=ROOT,
                        warm=True,
                    ),
                )
            except SpeechRecognitionError as error:
                raise HTTPException(
                    503,
                    "Speech recognition unavailable; check the local voice model installation",
                ) from error
            from .affect import incoming_cues

            update("listening", result["text"])
            incoming_cues.put(
                user_id, result["text"][:2000], result.get("voice_cues", {})
            )
            return {
                **result,
                "session_id": active_session,
                "timings": {
                    "transcription_ms": round(
                        (time.perf_counter() - transcription_started) * 1000
                    )
                },
            }


if __name__ == "__main__":
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=int(os.environ.get("CURIE_API_PORT", "8010")),
        log_level="warning",
    )
