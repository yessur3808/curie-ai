"""Deduplication, prompt caching, and query-relevant fact selection for ChatWorkflow."""

from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
import logging
import re
from threading import Lock
import time
from typing import Dict, Optional, Tuple

logger = logging.getLogger(__name__)

_FACT_STOP_WORDS = frozenset(
    "a an and are as at be by can do for from has have how i in is it me my of on "
    "or that the this to was what when where which who why with you your".split()
)


def select_relevant_facts(user_profile: dict, query: str, top_n: int = 8) -> dict:
    """Return the most query-relevant facts from *user_profile*.

    Always includes critical identity/locale facts (name, preferred_name,
    timezone, location, language) plus the top-*top_n* keyword-overlapping facts.
    """
    if not user_profile:
        return {}

    critical_keys = frozenset(
        {
            "name",
            "preferred_name",
            "timezone",
            "location",
            "language",
        }
    )
    critical = {
        k: v
        for k, v in user_profile.items()
        if k in critical_keys and not str(k).startswith("_")
    }

    query_words = {
        word
        for word in re.findall(r"[a-z0-9]+", query.casefold())
        if len(word) > 1 and word not in _FACT_STOP_WORDS
    }
    from memory.learning import is_protected_profile_key

    scored = []
    for k, v in user_profile.items():
        if (
            k in critical_keys
            or str(k).startswith("_")
            or is_protected_profile_key(str(k))
        ):
            continue
        fact_words = set(re.findall(r"[a-z0-9]+", f"{k} {v}".casefold()))
        score = len(query_words & fact_words)
        scored.append((score, k, v))

    scored.sort(key=lambda x: x[0], reverse=True)
    top_facts = {k: v for score, k, v in scored[:top_n] if score > 0}
    return {**critical, **top_facts}


_select_relevant_facts = select_relevant_facts


class MessageDedupeCache:
    """Platform-agnostic deduplication cache for incoming messages.

    Key format: ``{platform}:{external_chat_id}:{message_id}``.
    """

    def __init__(self, ttl_seconds: int = 600, max_size: int = 5000):
        self.ttl_seconds = ttl_seconds
        self.max_size = max_size
        self.cache: OrderedDict[str, Tuple[float, str]] = OrderedDict()
        self.lock = Lock()
        self.hits = 0
        self.misses = 0
        self.evictions = 0
        self.policy = {
            "name": "message_deduplication",
            "owner_scope": "platform and external conversation",
            "ttl_seconds": ttl_seconds,
            "max_size": max_size,
            "invalidation_event": "TTL expiry, connector identity reset, or process restart",
            "sensitivity": "personal",
        }

    def _cleanup_expired(self) -> None:
        now = time.time()
        expired = [
            k for k, (ts, _) in self.cache.items() if now - ts > self.ttl_seconds
        ]
        for k in expired:
            del self.cache[k]

    def get(
        self, platform: str, external_chat_id: str, message_id: str
    ) -> Optional[str]:
        """Return cached response if message was already processed, else None."""
        key = f"{platform}:{external_chat_id}:{message_id}"
        try:
            from memory import local_store
            from services.runtime_kernel import ingress_response

            response = ingress_response(local_store._PATH, key)
            if response is not None:
                self.hits += 1
                return response
        except Exception as exc:
            logger.warning(
                "Native ingress response lookup failed; using process-local cache: %s",
                exc,
            )
        with self.lock:
            self._cleanup_expired()
            if key in self.cache:
                self.hits += 1
                _ts, response = self.cache[key]
                logger.debug("Dedupe cache hit: %s", key)
                return response
            self.misses += 1
        return None

    def set(
        self, platform: str, external_chat_id: str, message_id: str, response: str
    ) -> None:
        """Store a processed message and its response (redacting credentials)."""
        from agent.turn_envelope import redact_secrets

        safe_response = redact_secrets(str(response))
        key = f"{platform}:{external_chat_id}:{message_id}"
        try:
            from memory import local_store
            from services.runtime_kernel import store_ingress_response

            store_ingress_response(local_store._PATH, key, safe_response)
        except Exception as exc:
            logger.warning(
                "Native ingress response persistence failed; using process-local cache: %s",
                exc,
            )
        with self.lock:
            self.cache[key] = (time.time(), safe_response)
            while len(self.cache) > self.max_size:
                self.cache.popitem(last=False)
                self.evictions += 1
            logger.debug("Dedupe cache set: %s", key)

    def stats(self) -> Dict:
        total = self.hits + self.misses
        return {
            **self.policy,
            "size": len(self.cache),
            "hits": self.hits,
            "misses": self.misses,
            "hit_rate_percent": round(self.hits / total * 100, 1) if total else 0.0,
            "evictions": self.evictions,
        }


class PromptCache:
    """Owner-scoped LRU cache for tokenized prompts."""

    def __init__(self, max_size: int = 100, ttl_seconds: int = 300):
        self.cache: OrderedDict[str, Tuple[float, str, int]] = OrderedDict()
        self.max_size = max_size
        self.ttl_seconds = max(1, int(ttl_seconds))
        self.lock = Lock()
        self.hits = 0
        self.misses = 0
        self.evictions = 0
        self.expirations = 0
        self.policy = {
            "name": "personalized_prompts",
            "owner_scope": "internal user identity",
            "ttl_seconds": self.ttl_seconds,
            "max_size": max_size,
            "invalidation_event": "TTL, persona change, profile/history change, or workflow reset",
            "sensitivity": "personal",
        }

    def _make_key(
        self,
        system_prompt: str,
        user_facts: Dict,
        history_str: str,
        time_bucket: str = "",
        internal_id: str = "",
    ) -> str:
        facts_str = (
            json.dumps(user_facts, sort_keys=True, default=str) if user_facts else ""
        )
        combined = f"{internal_id}|||{system_prompt}|||{facts_str}|||{history_str}|||{time_bucket}"
        return hashlib.sha256(combined.encode()).hexdigest()

    def get(
        self,
        system_prompt: str,
        user_facts: Dict,
        history_str: str,
        time_bucket: str = "",
        internal_id: str = "",
    ) -> Optional[Tuple]:
        key = self._make_key(
            system_prompt, user_facts, history_str, time_bucket, internal_id
        )
        with self.lock:
            if key in self.cache:
                entry = self.cache.pop(key)
                if time.monotonic() - entry[0] > self.ttl_seconds:
                    self.expirations += 1
                    self.misses += 1
                    return None
                self.hits += 1
                self.cache[key] = entry
                return entry[1:]
            self.misses += 1
        return None

    def set(
        self,
        system_prompt: str,
        user_facts: Dict,
        history_str: str,
        prompt_text: str,
        token_count: int,
        time_bucket: str = "",
        internal_id: str = "",
    ) -> None:
        key = self._make_key(
            system_prompt, user_facts, history_str, time_bucket, internal_id
        )
        with self.lock:
            if key in self.cache:
                del self.cache[key]
            self.cache[key] = (time.monotonic(), prompt_text, token_count)
            while len(self.cache) > self.max_size:
                self.cache.popitem(last=False)
                self.evictions += 1

    def stats(self) -> Dict:
        total = self.hits + self.misses
        hit_rate = (self.hits / total * 100) if total > 0 else 0
        return {
            **self.policy,
            "hits": self.hits,
            "misses": self.misses,
            "total": total,
            "hit_rate_percent": round(hit_rate, 1),
            "size": len(self.cache),
            "evictions": self.evictions,
            "expirations": self.expirations,
        }


__all__ = [
    "MessageDedupeCache",
    "PromptCache",
    "_FACT_STOP_WORDS",
    "_select_relevant_facts",
    "select_relevant_facts",
]
