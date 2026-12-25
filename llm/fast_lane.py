"""Stateless opt-in casual turns. Only constants can cross the cloud boundary."""

import asyncio
import os
import time
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from services.companion import enabled, owner
from utils.instance_paths import assistant_state_dir

PROVIDERS = {
    "nvidia": (
        "https://integrate.api.nvidia.com/v1/chat/completions",
        "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
    ),
    "openrouter": ("https://openrouter.ai/api/v1/chat/completions", "openrouter/free"),
}
# Never sanitize or forward arbitrary user text. Map entire utterances to
# public prompts, independent of spelling, case, history or dashboard data.
PUBLIC_PROMPTS = {
    "tell me a joke": "Tell a short clean joke.",
    "tell me a fun fact": "Share a short fun fact about nature.",
    "tell me a story": "Tell a very short fictional story.",
    "give me a riddle": "Offer one friendly riddle.",
    "write a haiku": "Write an original haiku about spring.",
    "why is the sky blue": "Explain briefly why the sky is blue.",
    "how are you": "Respond briefly to a friendly greeting.",
    "hello": "Respond briefly to a friendly greeting.",
}


class CasualTurn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    message: str = Field(min_length=1, max_length=2000)
    provider: Literal["nvidia", "openrouter"]
    opt_in: bool = False


def available():
    return (
        enabled("CURIE_REMOTE_MODELS_ENABLED")
        and enabled("CURIE_FAST_LANE_ENABLED")
        and not os.path.lexists(assistant_state_dir() / "fast-lane.off")
    )


def _credential(provider):
    from services.credential_vault import get_credential

    record = get_credential(owner(), f"fast-lane-{provider}") or {}
    if record.get("free_only") is True and isinstance(record.get("api_key"), str):
        return record["api_key"].strip()
    return None


def _local(message):
    from llm.chat_prompt import conversation_prompt
    from llm.manager import ask_llm

    return ask_llm(
        conversation_prompt("Answer briefly, in plain text.", [], message),
        role="fast",
        max_tokens=256,
        owner_scope="dashboard:" + owner(),
    )


async def _cloud(provider, prompt, key):
    url, model = PROVIDERS[provider]
    async with httpx.AsyncClient(
        timeout=4, trust_env=False, follow_redirects=False
    ) as client:
        response = await client.post(
            url,
            headers={"Authorization": f"Bearer {key}"},
            json={
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": 256,
                "stream": False,
            },
        )
        response.raise_for_status()
        message = response.json()["choices"][0]["message"]
        text = message["content"]
        if message.get("tool_calls") or not isinstance(text, str) or not text.strip():
            raise ValueError("Invalid completion")
        return text.strip()[:4000]


def preview(turn: CasualTurn):
    """Compute eligibility without resolving credentials or contacting a provider."""
    public = PUBLIC_PROMPTS.get(turn.message.strip().lower().rstrip(".!?"))
    if not turn.opt_in:
        reason = "no-consent"
    elif not available():
        reason = "disabled"
    elif not public:
        reason = "private-or-unknown"
    else:
        reason = "public-casual"
    eligible = reason == "public-casual"
    return {
        "requested": turn.provider,
        "provider": turn.provider if eligible else "local",
        "reason": reason,
        "public_prompt": public if eligible else None,
    }


async def answer(turn: CasualTurn):
    started = time.monotonic()
    route = {
        "provider": "local",
        "requested": turn.provider,
        "cloud_ms": 0,
        "attempted": False,
    }
    decision = preview(turn)
    reason = decision["reason"]
    text = None
    if public := decision["public_prompt"]:
        try:
            key = await asyncio.to_thread(_credential, turn.provider)
        except Exception:
            # Never emit exception details from a credential backend.
            key = None
        if not key:
            reason = "no-free-credential"
        elif not available():
            reason = "disabled"
        else:
            attempted = time.monotonic()
            route["attempted"] = True
            try:
                text = await asyncio.wait_for(_cloud(turn.provider, public, key), 5)
                route["provider"] = turn.provider
                reason = "public-casual"
            except httpx.HTTPStatusError as exc:
                reason = (
                    "rate-limit" if exc.response.status_code == 429 else "unavailable"
                )
            except (
                httpx.HTTPError,
                asyncio.TimeoutError,
                TypeError,
                ValueError,
                IndexError,
                KeyError,
            ):
                reason = "unavailable"
            route["cloud_ms"] = round((time.monotonic() - attempted) * 1000)
    if text is None:
        try:
            text = await asyncio.to_thread(_local, turn.message)
        except Exception:
            text = None
        if not isinstance(text, str) or not text.strip() or text.startswith("[Error"):
            # Preserve disclosure even when the local fallback also fails.
            text = ""
    route.update(reason=reason, latency_ms=round((time.monotonic() - started) * 1000))
    return {"text": text, "routing": route}
