# connectors/kakaotalk.py
"""
KakaoTalk connector – transport-only concerns.

Receives messages from the KakaoTalk i Open Builder skill server webhook,
normalises them to the standard ChatWorkflow format, and returns responses.

Architecture
------------
The connector exposes a FastAPI sub-application mounted on the main app.
The Kakao i Open Builder sends HTTP POST requests to the skill server URL.

                ┌────────────────────────────────┐
  KakaoTalk ──►│  /kakao/webhook  (skill server) │◄──► This connector
  i Open Builder└────────────────────────────────┘

Setup
-----
1. Create a KakaoTalk chatbot at https://i.kakao.com/
2. Add a skill and set the skill server URL::

       https://<your-host>/kakao/webhook

Kakao i Open Builder sends a JSON body conforming to their SkillPayload spec.
The connector returns a JSON body conforming to their SkillResponse spec.

Note: Kakao i Open Builder does not provide a request signing mechanism for
skill server calls.  Restrict access to the endpoint at the network/proxy
layer (e.g. IP allowlist) rather than relying on application-layer secrets.
"""

import datetime
import logging
import os
import uuid
from typing import Optional

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from agent.chat_workflow import ChatWorkflow
from memory import UserManager

load_dotenv()
logger = logging.getLogger(__name__)

# Shared ChatWorkflow instance (set by main.py)
_workflow: Optional[ChatWorkflow] = None

# Sub-application that the main FastAPI app mounts at /kakao
kakao_app = FastAPI(title="Curie AI – KakaoTalk connector")


def set_workflow(workflow: ChatWorkflow) -> None:
    """Set the shared ChatWorkflow instance (called from main.py)."""
    global _workflow
    _workflow = workflow


def _get_internal_id(kakao_user_id: str) -> str:
    """Map a KakaoTalk user ID to the internal UUID used across all platforms."""
    return UserManager.get_or_create_user_internal_id(
        channel="kakaotalk",
        external_id=kakao_user_id,
        secret_username=f"kakaotalk_{kakao_user_id}",
        updated_by="kakao_bot",
    )


def _build_skill_response(text: str) -> dict:
    """Build a Kakao i Open Builder SkillResponse payload."""
    return {
        "version": "2.0",
        "template": {
            "outputs": [
                {
                    "simpleText": {
                        "text": text,
                    }
                }
            ]
        },
    }


def _verify_kakao_webhook(request: Request) -> tuple[bool, int, str]:
    """Fail-closed shared-secret verification for KakaoTalk webhook requests."""
    import secrets

    configured = os.getenv("KAKAO_WEBHOOK_SECRET", "").strip()
    if not configured:
        if os.getenv("KAKAO_ALLOW_UNVERIFIED", "").strip().lower() == "true":
            return True, 200, ""
        logger.error(
            "KAKAO_WEBHOOK_SECRET is not set. Rejecting KakaoTalk webhook request. "
            "Set KAKAO_ALLOW_UNVERIFIED=true only for local development."
        )
        return False, 500, "KAKAO_WEBHOOK_SECRET not configured"
    auth = str(request.headers.get("authorization") or "").strip()
    provided = (
        auth[7:].strip()
        if auth.lower().startswith("bearer ")
        else str(request.headers.get("x-kakao-webhook-secret") or "").strip()
    )
    if not provided or not secrets.compare_digest(configured, provided):
        return False, 401, "Unauthorized"
    return True, 200, ""


@kakao_app.post("/webhook")
async def kakao_webhook(request: Request) -> JSONResponse:
    """
    Kakao i Open Builder skill server endpoint.

    Kakao sends SkillPayload objects here.  We extract the user utterance,
    process it through ChatWorkflow, and return a SkillResponse payload.
    """
    if not _workflow:
        return JSONResponse(
            content=_build_skill_response("❌ System not initialized."),
            status_code=503,
        )

    ok, status_code, detail = _verify_kakao_webhook(request)
    if not ok:
        return JSONResponse(content={"error": detail}, status_code=status_code)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse(content={"error": "Invalid JSON"}, status_code=400)

    # Extract utterance text (Kakao SkillPayload v2 schema)
    utterance = (body.get("userRequest") or {}).get("utterance", "").strip()
    kakao_user_id = ((body.get("userRequest") or {}).get("user") or {}).get(
        "id", "unknown"
    )
    block_id = str((body.get("action") or {}).get("id") or "skill")
    # Kakao SkillPayload v2 action.id is a static block ID; include a unique
    # per-request suffix so subsequent user turns never collide in dedupe_cache.
    unique_msg_id = f"{block_id}:{uuid.uuid4().hex[:12]}"

    if not utterance:
        return JSONResponse(
            content=_build_skill_response("Please send a text message."),
            status_code=200,
        )

    internal_id = _get_internal_id(kakao_user_id)
    normalized_input = {
        "platform": "kakaotalk",
        "external_user_id": kakao_user_id,
        "external_chat_id": kakao_user_id,
        "message_id": unique_msg_id,
        "text": utterance,
        "timestamp": datetime.datetime.now(datetime.timezone.utc),
        "internal_id": internal_id,
        "connector_account_id": block_id,
        "attachments": [],
    }

    result = await _workflow.process_message(normalized_input)
    response_text = result.get("text", "[Error: No response]")

    return JSONResponse(
        content=_build_skill_response(response_text),
        status_code=200,
    )


def mount_on(app: FastAPI) -> None:
    """Mount the KakaoTalk sub-application on the main FastAPI app."""
    app.mount("/kakao", kakao_app)
    logger.info("KakaoTalk connector mounted at /kakao/webhook")
