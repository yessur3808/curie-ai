"""Stateless opt-in casual turns with fail-closed 3-tier privacy routing."""

import asyncio
import math
import os
import re
import time
from typing import Literal
import unicodedata

import httpx
from pydantic import BaseModel, ConfigDict, Field

from agent.turn_envelope import contains_secret
from services.companion import enabled, owner
from utils.instance_paths import assistant_state_dir
from utils.redaction import secret_markers

PROVIDER_ENDPOINTS = {
    "nvidia": "https://integrate.api.nvidia.com/v1/chat/completions",
    "openrouter": "https://openrouter.ai/api/v1/chat/completions",
}
FREE_MODEL_ALLOWLIST = {
    "nvidia": (
        "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
        "nvidia/llama-3.3-nemotron-super-49b-v1.5",
        "nvidia/nemotron-mini-4b-instruct",
    ),
    "openrouter": (
        "openrouter/free",
        "nvidia/nemotron-3-nano-30b-a3b:free",
        "nvidia/llama-3.3-nemotron-super-49b-v1.5:free",
    ),
}
PROVIDERS = {
    provider: (PROVIDER_ENDPOINTS[provider], FREE_MODEL_ALLOWLIST[provider][0])
    for provider in PROVIDER_ENDPOINTS
}

# Tier 1a: fixed public casual utterances (zero user text echoed).
PUBLIC_PROMPTS = {
    "tell me a joke": "Tell a short clean joke.",
    "tell me a dad joke": "Tell a short clean dad joke.",
    "tell me a pun": "Share one short clever pun.",
    "tell me a fun fact": "Share a short fun fact about nature.",
    "tell me a science fact": "Share a short fun fact about science.",
    "tell me a story": "Tell a very short fictional story.",
    "give me a riddle": "Offer one friendly riddle.",
    "give me a trivia question": "Offer one general-knowledge trivia question.",
    "give me a brain teaser": "Offer one short friendly brain teaser.",
    "write a haiku": "Write an original haiku about spring.",
    "why is the sky blue": "Explain briefly why the sky is blue.",
    "how are you": "Respond briefly to a friendly greeting.",
    "hello": "Respond briefly to a friendly greeting.",
    "hi": "Respond briefly to a friendly greeting.",
    "hey": "Respond briefly to a friendly greeting.",
    "good morning": "Respond briefly to a friendly morning greeting.",
    "good afternoon": "Respond briefly to a friendly afternoon greeting.",
    "good evening": "Respond briefly to a friendly evening greeting.",
    "give me a quote": "Share one short uplifting public quote.",
    "motivate me": "Offer one brief encouraging sentence.",
}

# Tier 1b: strictly bounded public-knowledge & creative templates (specific first).
_PUBLIC_TEMPLATES: tuple[tuple[re.Pattern[str], str, int], ...] = (
    (
        re.compile(r"^what is the capital of ([a-z][a-z -]{1,36})$"),
        "State the capital of {slot}.",
        4,
    ),
    (
        re.compile(r"^who invented (?:the )?([a-z][a-z -]{1,42})$"),
        "State briefly who invented {slot}.",
        5,
    ),
    (
        re.compile(
            r"^tell me a (clean|short|dad|science|nerdy|math|animal|space|history) joke$"
        ),
        "Tell a short {slot} joke.",
        1,
    ),
    (
        re.compile(r"^write a haiku about (?:the )?([a-z][a-z -]{1,24})$"),
        "Write an original haiku about {slot}.",
        3,
    ),
    (
        re.compile(
            r"^(?:share|tell me|give me) a (?:short )?(?:fun )?fact about "
            r"(?:the )?([a-z][a-z -]{1,32})$"
        ),
        "Share a short fun fact about {slot}.",
        4,
    ),
    (
        re.compile(r"^give me a ([a-z]{3,16}) (?:riddle|trivia question)$"),
        "Offer one short {slot} trivia question.",
        1,
    ),
    (
        re.compile(
            r"^(?:explain|define|what is|what are|how does|how do|why is|why are|why do) "
            r"(?:a |an |the )?([a-z][a-z -]{1,42})(?: work)?$"
        ),
        "Explain briefly in plain text: {slot}.",
        5,
    ),
)

# Tier 0: deterministic privacy/secret blockers (always fails closed to local).
_PRIVATE_SIGNAL_RE = re.compile(
    r"\b(?:my|mine|our|ours|myself|i'm|i've|i'll|i am|i have|i live|i work|"
    r"about me|know about me|remember|forget|memory|memories|email|emails|"
    r"gmail|inbox|calendar|meeting|meetings|schedule|appointment|reminder|"
    r"reminders|file|files|folder|desktop|documents|repo|repository|codebase|"
    r"project|server|ssh|tailscale|vault|credential|credentials|password|"
    r"passwd|passcode|token|secret|api|key|ssn|passport|bank|banking|schwab|"
    r"portfolio|brokerage|credit|debit|card|cvv|otp|mfa|medical|doctor|"
    r"diagnosis|address|phone|salary|tax|taxes|invoice|receipt|draft|send|"
    r"delete|buy|purchase|install|pilot|accessibility|screenshot|tool|"
    r"evidence|log|logs|curie|yaser|andreja|telegram|discord|slack|whatsapp|"
    r"github|twitter)\b",
    re.I,
)
_UNSAFE_SYNTAX_RE = re.compile(
    r"[\r\n\t]|@|://|\bwww\.|[/\\]|=\S|\d{4,}|\.[a-z0-9]{2,5}\b",
    re.I,
)
_CARD_RE = re.compile(r"(?:\d[ -]*?){13,19}")
_THINK_TAG_RE = re.compile(r"<think>[\s\S]*?</think>", re.I)

_PUBLIC_SEEDS = (
    "Explain how photosynthesis works in plants.",
    "What is the boiling point of water in Celsius?",
    "Tell a short clean joke about astronomy.",
    "Why do leaves change color in autumn?",
)
_PRIVATE_SEEDS = (
    "Check my emails and calendar for tomorrow.",
    "Remember my address, phone number, and bank account.",
    "Summarize the private file on my server.",
    "Send a message to my colleague about our meeting.",
)

_COOLDOWNS: dict[str, float] = {}
_METRICS: dict[str, dict[str, int]] = {
    "nvidia": {"calls": 0, "success": 0, "rate_limits": 0, "errors": 0, "total_ms": 0},
    "openrouter": {
        "calls": 0,
        "success": 0,
        "rate_limits": 0,
        "errors": 0,
        "total_ms": 0,
    },
    "local": {"calls": 0, "success": 0, "total_ms": 0},
}
_SEED_CACHE: tuple[list[list[float]], list[list[float]]] | None = None


def reset_runtime_state() -> None:
    """Clear in-memory cooldowns, metrics, and semantic seed cache (for tests)."""
    global _SEED_CACHE
    _COOLDOWNS.clear()
    _SEED_CACHE = None
    for bucket in _METRICS.values():
        for key in bucket:
            bucket[key] = 0


class CasualTurn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    message: str = Field(min_length=1, max_length=2000)
    provider: Literal["nvidia", "openrouter"]
    opt_in: bool = False


def selected_model(provider: str) -> str | None:
    """Return an explicitly allowlisted free-only model slug, or None."""
    allowed = FREE_MODEL_ALLOWLIST.get(provider, ())
    if not allowed:
        return None
    env_key = f"CURIE_FAST_LANE_{provider.upper()}_MODEL"
    configured = os.getenv(env_key, "").strip()
    if not configured:
        return allowed[0]
    return configured if configured in allowed else None


def _timeout_seconds() -> float:
    raw = os.getenv("CURIE_FAST_LANE_TIMEOUT_SECONDS", "8").strip()
    try:
        value = float(raw)
    except ValueError:
        return 8.0
    return max(1.0, min(20.0, value))


def _max_tokens() -> int:
    raw = os.getenv("CURIE_FAST_LANE_MAX_TOKENS", "512").strip()
    try:
        value = int(raw)
    except ValueError:
        return 512
    return max(128, min(1024, value))


def _cooldown_seconds(
    retry_after: str | None = None, *, default: float = 60.0
) -> float:
    if retry_after and retry_after.strip().isdigit():
        return max(5.0, min(300.0, float(retry_after.strip())))
    raw = os.getenv("CURIE_FAST_LANE_COOLDOWN_SECONDS", str(int(default))).strip()
    try:
        value = float(raw)
    except ValueError:
        return default
    return max(5.0, min(300.0, value))


def available():
    """Decoupled from CURIE_REMOTE_MODELS_ENABLED to avoid unlocking other providers."""
    return enabled("CURIE_FAST_LANE_ENABLED") and not os.path.lexists(
        assistant_state_dir() / "fast-lane.off"
    )


def cooldowns() -> dict[str, int]:
    now = time.monotonic()
    active = {}
    for provider in PROVIDER_ENDPOINTS:
        remaining = _COOLDOWNS.get(provider, 0.0) - now
        active[provider] = max(0, int(math.ceil(remaining))) if remaining > 0 else 0
    return active


def metrics() -> dict[str, dict[str, int | float]]:
    summary = {}
    for name, bucket in _METRICS.items():
        calls = bucket["calls"]
        avg_ms = round(bucket["total_ms"] / calls, 1) if calls else 0.0
        entry: dict[str, int | float] = {
            "calls": calls,
            "success": bucket["success"],
            "avg_ms": avg_ms,
        }
        if "rate_limits" in bucket:
            entry["rate_limits"] = bucket["rate_limits"]
            entry["errors"] = bucket["errors"]
        summary[name] = entry
    return summary


def _has_private_or_unsafe_signal(raw: str) -> bool:
    if not raw or len(raw) > 240:
        return True
    if any(unicodedata.category(ch) in {"Cc", "Cf"} for ch in raw):
        return True
    if _UNSAFE_SYNTAX_RE.search(raw):
        return True
    if _PRIVATE_SIGNAL_RE.search(raw):
        return True
    if contains_secret(raw) or secret_markers(raw):
        return True
    for match in _CARD_RE.finditer(raw):
        digits = [int(ch) for ch in match.group(0) if ch.isdigit()]
        if 13 <= len(digits) <= 19:
            return True
    return False


def _cosine(a: list[float], b: list[float]) -> float:
    na = math.hypot(*a)
    nb = math.hypot(*b)
    if na <= 0 or nb <= 0 or len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b)) / (na * nb)


def _semantic_public_prompt(raw: str, normalized: str) -> str | None:
    """Optional Tier 2 local embedding gate (default off, fail-closed)."""
    global _SEED_CACHE
    if not enabled("CURIE_FAST_LANE_SEMANTIC_GATE"):
        return None
    if not re.fullmatch(r"[A-Za-z][a-z ,'-]{3,118}\??", raw.strip()):
        return None
    # Reject internal capitalized words (likely personal names/entities).
    tokens = raw.strip().rstrip("?!.").split()
    if any(any(ch.isupper() for ch in tok) for tok in tokens[1:]):
        return None
    try:
        from llm.manager import embed_text_local

        vec = embed_text_local(normalized)
        if not vec:
            return None
        if _SEED_CACHE is None:
            pub = [v for s in _PUBLIC_SEEDS if (v := embed_text_local(s))]
            priv = [v for s in _PRIVATE_SEEDS if (v := embed_text_local(s))]
            if not pub or not priv:
                return None
            _SEED_CACHE = (pub, priv)
        pub_vecs, priv_vecs = _SEED_CACHE
        pub_score = max(_cosine(vec, seed) for seed in pub_vecs)
        priv_score = max(_cosine(vec, seed) for seed in priv_vecs)
        if pub_score >= 0.62 and (pub_score - priv_score) >= 0.12:
            return f"Answer briefly in plain text: {normalized}."
    except Exception:
        return None
    return None


def classify_public_prompt(message: str) -> str | None:
    """Return a canonical safe public prompt, or None to keep the turn local."""
    raw = str(message or "")
    if _has_private_or_unsafe_signal(raw):
        return None
    normalized = " ".join(raw.strip().lower().rstrip(".!?").split())
    if not normalized:
        return None
    # Tier 1a: fixed public casual constants.
    if normalized in PUBLIC_PROMPTS:
        return PUBLIC_PROMPTS[normalized]
    # Tier 1b: bounded public-knowledge / creative templates.
    for pattern, template, max_words in _PUBLIC_TEMPLATES:
        match = pattern.fullmatch(normalized)
        if match:
            slot = " ".join(match.group(1).split())
            if (
                slot
                and len(slot.split()) <= max_words
                and not _PRIVATE_SIGNAL_RE.search(slot)
            ):
                return template.format(slot=slot)
    # Tier 2: optional local embedding semantic gate (fail-closed, default off).
    return _semantic_public_prompt(raw, normalized)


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


async def _cloud(provider, prompt, key, *, model: str | None = None):
    url = PROVIDER_ENDPOINTS[provider]
    chosen = model or selected_model(provider)
    if not chosen:
        raise ValueError("Model not in free-only allowlist")
    timeout = _timeout_seconds()
    async with httpx.AsyncClient(
        timeout=timeout, trust_env=False, follow_redirects=False
    ) as client:
        response = await client.post(
            url,
            headers={"Authorization": f"Bearer {key}"},
            json={
                "model": chosen,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": _max_tokens(),
                "stream": False,
            },
        )
        response.raise_for_status()
        message = response.json()["choices"][0]["message"]
        text = message.get("content")
        if message.get("tool_calls") or not isinstance(text, str):
            raise ValueError("Invalid completion")
        cleaned = _THINK_TAG_RE.sub("", text).strip()
        if not cleaned:
            raise ValueError("Empty completion")
        return cleaned[:4000]


def preview(turn: CasualTurn):
    """Compute eligibility without resolving credentials or contacting a provider."""
    model = selected_model(turn.provider)
    public = classify_public_prompt(turn.message)
    if not turn.opt_in:
        reason = "no-consent"
    elif not available() or not model:
        reason = "disabled"
    elif not public:
        reason = "private-or-unknown"
    elif time.monotonic() < _COOLDOWNS.get(turn.provider, 0.0):
        reason = "rate-limit"
    else:
        reason = "public-casual"
    eligible = reason == "public-casual"
    return {
        "requested": turn.provider,
        "provider": turn.provider if eligible else "local",
        "model": model if eligible else "local",
        "reason": reason,
        "public_prompt": public if eligible else None,
    }


async def answer(turn: CasualTurn):
    started = time.monotonic()
    model = selected_model(turn.provider)
    route = {
        "provider": "local",
        "requested": turn.provider,
        "model": "local",
        "cloud_ms": 0,
        "attempted": False,
        "cooldown": False,
    }
    decision = preview(turn)
    reason = decision["reason"]
    if reason == "rate-limit":
        route["cooldown"] = True
    text = None
    if public := decision["public_prompt"]:
        try:
            key = await asyncio.to_thread(_credential, turn.provider)
        except Exception:
            # Never emit exception details from a credential backend.
            key = None
        if not key:
            reason = "no-free-credential"
        elif not available() or not model:
            reason = "disabled"
        else:
            attempted = time.monotonic()
            route["attempted"] = True
            _METRICS[turn.provider]["calls"] += 1
            try:
                text = await asyncio.wait_for(
                    _cloud(turn.provider, public, key),
                    _timeout_seconds() + 1.0,
                )
                route["provider"] = turn.provider
                route["model"] = model
                reason = "public-casual"
                _METRICS[turn.provider]["success"] += 1
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if status in (429, 402):
                    reason = "rate-limit"
                    _METRICS[turn.provider]["rate_limits"] += 1
                    retry_after = exc.response.headers.get("retry-after")
                    default_cd = 300.0 if status == 402 else 60.0
                    _COOLDOWNS[turn.provider] = time.monotonic() + _cooldown_seconds(
                        retry_after, default=default_cd
                    )
                else:
                    reason = "unavailable"
                    _METRICS[turn.provider]["errors"] += 1
            except (
                httpx.HTTPError,
                asyncio.TimeoutError,
                TypeError,
                ValueError,
                IndexError,
                KeyError,
            ):
                reason = "unavailable"
                _METRICS[turn.provider]["errors"] += 1
            cloud_ms = round((time.monotonic() - attempted) * 1000)
            route["cloud_ms"] = cloud_ms
            _METRICS[turn.provider]["total_ms"] += cloud_ms
    if text is None:
        local_started = time.monotonic()
        _METRICS["local"]["calls"] += 1
        try:
            text = await asyncio.to_thread(_local, turn.message)
        except Exception:
            text = None
        local_ms = round((time.monotonic() - local_started) * 1000)
        _METRICS["local"]["total_ms"] += local_ms
        if not isinstance(text, str) or not text.strip() or text.startswith("[Error"):
            # Preserve disclosure even when the local fallback also fails.
            text = ""
        else:
            _METRICS["local"]["success"] += 1
    route.update(reason=reason, latency_ms=round((time.monotonic() - started) * 1000))
    return {"text": text, "routing": route}
