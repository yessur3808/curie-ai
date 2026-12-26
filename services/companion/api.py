"""Private routes mounted only on the existing dashboard voice bridge."""

import os
import secrets
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import Field

from llm import fast_lane
from utils.instance_paths import assistant_state_dir
from . import owner
from .pilot import Decision, Next, Pilot, Plan, Result, Strict
from .presence import presence
from .wake import Wake

MAX_BODY_BYTES = 270000


def _matches(expected, actual):
    return bool(expected) and secrets.compare_digest(expected.encode(), actual.encode())


def _voice_secret():
    return os.getenv("CURIE_VOICE_API_TOKEN", "").strip()


async def require_owner(request: Request):
    token = os.getenv("CURIE_COMPANION_OWNER_TOKEN", "").strip()
    if token == _voice_secret() or not _matches(
        token, request.headers.get("x-curie-owner-token", "")
    ):
        raise HTTPException(403, "Separate owner authorization required")


class PrivateRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def private(request: Request):
            auth = request.headers.get("authorization", "")
            if (
                not owner()
                or not auth.startswith("Bearer ")
                or not _matches(_voice_secret(), auth[7:])
            ):
                raise HTTPException(401, "Companion authentication required")
            if request.method == "POST":
                size = request.headers.get("content-length")
                if size is not None:
                    if (
                        not size.isdecimal()
                        or len(size) > 7
                        or int(size) > MAX_BODY_BYTES
                    ):
                        raise HTTPException(413, "Bounded request required")
                # Enforce the exact byte cap on streamed / chunked / HTTP/2 bodies
                # without breaking empty-body control endpoints like /pilot/stop.
                original_receive = request._receive
                received = 0

                async def bounded_receive():
                    nonlocal received
                    message = await original_receive()
                    if message.get("type") == "http.request":
                        received += len(message.get("body", b""))
                        if received > MAX_BODY_BYTES:
                            raise HTTPException(413, "Bounded request required")
                    return message

                request._receive = bounded_receive
            try:
                response = await handle(request)
            except RequestValidationError as exc:
                # Never echo private prompts, tokens or rejected action parameters.
                raise HTTPException(422, "Invalid companion request") from exc
            except HTTPException:
                raise
            except Exception as exc:
                raise HTTPException(503, "Companion service unavailable") from exc
            response.headers["Cache-Control"] = "no-store"
            return response

        return private


router = APIRouter(prefix="/companion/v1", route_class=PrivateRoute)
owner_only = [Depends(require_owner)]
pilot = Pilot()
wake = Wake()


@router.get("/status")
async def status():
    return {
        "version": 1,
        "presence": presence.current,
        "wake": wake.status(),
        "pilot": pilot.status(),
        "cloud": {
            "enabled": fast_lane.available(),
            "providers": list(fast_lane.PROVIDERS),
            "models": {
                p: fast_lane.selected_model(p) for p in fast_lane.PROVIDER_ENDPOINTS
            },
            "cooldowns": fast_lane.cooldowns(),
            "metrics": fast_lane.metrics(),
        },
    }


@router.get("/events")
async def events():
    return StreamingResponse(
        presence.stream(),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no"},
    )


class Transition(Strict):
    state: Literal["idle", "listening", "speaking", "error"]
    transcript: str = Field(default="", max_length=2000)


@router.post("/presence")
async def transition(event: Transition):
    return presence.publish(
        event.state, event.transcript, ttl=15 if event.state == "idle" else 120
    )


@router.delete("/wake/enroll", dependencies=owner_only)
async def clear():
    return await wake.clear()


@router.post("/wake/{mode}")
async def capture(
    mode: Literal["enroll", "check", "verify"],
    request: Request,
    file: UploadFile = File(...),
    source: str = Form(...),
    playback_active: bool = Form(...),
    challenge_id: str | None = Form(default=None),
):
    if mode == "enroll":
        await require_owner(request)
    with presence.activity(owner(), "listening"):
        return await wake.evaluate(
            mode,
            await file.read(MAX_BODY_BYTES),
            source,
            playback_active,
            challenge_id=challenge_id,
        )


@router.post("/pilot/plans")
async def preview(plan: Plan):
    result = pilot.preview(plan)
    if not plan.dry_run:
        presence.publish("approval-needed")
    return result


@router.get("/pilot/pending", dependencies=owner_only)
async def pending():
    return {"plans": pilot.pending_plans()}


@router.post("/pilot/decide", dependencies=owner_only)
async def decide(decision: Decision):
    result = pilot.decide(decision)
    if decision.approve:
        presence.publish("tool-running")
    else:
        presence.publish("approval-needed" if pilot.pending_plans() else "idle")
    return result


@router.post("/pilot/next", dependencies=owner_only)
async def next_step(step: Next):
    return pilot.next_step(step)


@router.post("/pilot/result", dependencies=owner_only)
async def report(result: Result):
    response = pilot.finish(result)
    presence.publish("idle" if result.outcome == "completed" else "error")
    return response


@router.post("/pilot/stop")
async def stop():
    presence.publish("error")
    return pilot.stop()


@router.post("/pilot/reset", dependencies=owner_only)
async def reset():
    result = pilot.reset()
    presence.publish("idle")
    return result


@router.post("/casual/preview")
async def route_preview(turn: fast_lane.CasualTurn):
    return fast_lane.preview(turn)


@router.post("/casual/stop", dependencies=owner_only)
async def disable_cloud():
    path = assistant_state_dir() / "fast-lane.off"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.touch(mode=0o600)
    return {"enabled": False}


@router.post("/casual")
async def casual(turn: fast_lane.CasualTurn):
    with presence.activity(owner(), "thinking") as update:
        result = await fast_lane.answer(turn)
        if not result["text"]:
            update("error")
            return JSONResponse(status_code=503, content=result)
        update("thinking", result["text"])
        return result
