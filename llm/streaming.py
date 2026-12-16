"""Streaming utilities: hidden-reasoning filter, sentence pipelining, and throttled chat edits."""

from __future__ import annotations

import asyncio
import inspect
import re
import time
from typing import Any, Awaitable, Callable

_ABBREVIATIONS = frozenset(
    {
        "mr",
        "mrs",
        "ms",
        "dr",
        "prof",
        "sr",
        "jr",
        "vs",
        "etc",
        "e.g",
        "i.e",
        "st",
        "ave",
        "fig",
        "no",
    }
)
_SENTENCE_BREAK = re.compile(r"([.!?]+(?:\s+|$)|\n+)")
_THINK_OPEN = re.compile(r"<(?:think|thinking|thought|reasoning|analysis)>", re.I)
_THINK_CLOSE = re.compile(r"</(?:think|thinking|thought|reasoning|analysis)>", re.I)


class ThinkTagStripper:
    """Incrementally remove hidden <think>...</think> spans from streamed deltas."""

    def __init__(self, *, start_inside_think: bool = False) -> None:
        self._inside_think = bool(start_inside_think)
        self._pending = ""

    def feed(self, delta: str) -> str:
        if not delta:
            return ""
        text = self._pending + delta
        self._pending = ""
        out: list[str] = []

        while text:
            if self._inside_think:
                close_match = _THINK_CLOSE.search(text)
                if close_match is None:
                    # Retain trailing partial tag prefix in case </think> spans chunks.
                    lt = text.rfind("<")
                    self._pending = (
                        text[lt:] if lt >= 0 and len(text) - lt <= 16 else ""
                    )
                    return "".join(out)
                text = text[close_match.end() :]
                self._inside_think = False
                continue

            open_match = _THINK_OPEN.search(text)
            if open_match is None:
                # Hold back any incomplete '<...' tail that could begin a think tag.
                lt = text.rfind("<")
                if lt >= 0 and len(text) - lt <= 14 and ">" not in text[lt:]:
                    out.append(text[:lt])
                    self._pending = text[lt:]
                else:
                    out.append(text)
                return "".join(out)

            out.append(text[: open_match.start()])
            text = text[open_match.end() :]
            self._inside_think = True

        return "".join(out)

    def flush(self) -> str:
        if self._inside_think:
            self._pending = ""
            return ""
        rem = self._pending
        self._pending = ""
        return rem


class SentenceBuffer:
    """Incrementally emit complete spoken sentences for low-latency TTS pipelining."""

    def __init__(self, *, min_chars: int = 18) -> None:
        self._min_chars = max(1, int(min_chars))
        self._buffer = ""

    def feed(self, delta: str) -> list[str]:
        if not delta:
            return []
        self._buffer += delta
        emitted: list[str] = []
        while True:
            match = _SENTENCE_BREAK.search(self._buffer)
            if match is None:
                break
            end = match.end()
            candidate = self._buffer[:end].strip()
            # Avoid splitting decimals (e.g. "3.14") or common abbreviations ("Dr.").
            if candidate.endswith("."):
                prev_word = re.findall(r"[A-Za-z0-9.]+$", candidate[:-1])
                if prev_word and (
                    prev_word[-1].casefold() in _ABBREVIATIONS
                    or (
                        prev_word[-1].isdigit()
                        and end < len(self._buffer)
                        and self._buffer[end : end + 1].isdigit()
                    )
                ):
                    # Wait for more text after the abbreviation/decimal.
                    next_match = _SENTENCE_BREAK.search(self._buffer, pos=end)
                    if next_match is None:
                        break
                    end = next_match.end()
                    candidate = self._buffer[:end].strip()
            if len(candidate) < self._min_chars and "\n" not in match.group(0):
                next_match = _SENTENCE_BREAK.search(self._buffer, pos=end)
                if next_match is None:
                    break
                end = next_match.end()
                candidate = self._buffer[:end].strip()
            if candidate:
                emitted.append(candidate)
            self._buffer = self._buffer[end:].lstrip()
        return emitted

    def flush(self) -> list[str]:
        rem = self._buffer.strip()
        self._buffer = ""
        return [rem] if rem else []


class ThrottledStreamEditor:
    """Deliver live token streams to chat connectors via rate-limited message edits."""

    def __init__(
        self,
        send_initial: Callable[[str], Awaitable[object]],
        edit_message: Callable[[object, str], Awaitable[None]],
        *,
        edit_interval: float = 0.55,
        min_chars: int = 18,
        max_preview_chars: int = 3800,
    ) -> None:
        self._send_initial = send_initial
        self._edit_message = edit_message
        self._edit_interval = max(0.2, float(edit_interval))
        self._min_chars = max(1, int(min_chars))
        self._max_preview_chars = max(128, int(max_preview_chars))
        self._stripper = ThinkTagStripper()
        self._accumulated = ""
        self._last_sent = ""
        self._last_edit_at = 0.0
        self._message_handle: object | None = None
        self._lock = asyncio.Lock()

    @property
    def sent_handle(self) -> object | None:
        return self._message_handle

    async def on_token(self, delta: str) -> None:
        visible = self._stripper.feed(delta)
        if not visible:
            return
        async with self._lock:
            self._accumulated += visible
            preview = self._accumulated.strip()[: self._max_preview_chars]
            if not preview or preview == self._last_sent:
                return
            now = time.monotonic()
            if self._message_handle is None:
                if len(preview) < self._min_chars:
                    return
                self._message_handle = await self._send_initial(preview + " ▍")
                self._last_sent = preview
                self._last_edit_at = now
            elif (
                now - self._last_edit_at >= self._edit_interval
                and len(preview) - len(self._last_sent) >= 8
            ):
                await self._edit_message(self._message_handle, preview + " ▍")
                self._last_sent = preview
                self._last_edit_at = now

    async def finalize(self, final_text: str) -> bool:
        """Finalize the progressive message with the verified answer.

        Returns True when an in-place progressive message was finalized (caller
        does not need to send a duplicate message), or False when nothing was
        streamed yet, the response exceeds max_preview_chars, or the edit failed.
        """
        async with self._lock:
            if self._message_handle is None:
                return False
            clean = str(final_text or "").strip()
            if not clean or len(clean) > self._max_preview_chars:
                return False
            try:
                edited = await self._edit_message(self._message_handle, clean)
            except Exception:
                return False
            return edited is not False

    async def discard(
        self, delete_fn: Callable[[Any], Awaitable[Any]] | None = None
    ) -> None:
        """Best-effort removal of an orphaned preview message before chunked/voice delivery."""
        async with self._lock:
            handle = self._message_handle
            self._message_handle = None
        if handle is not None and delete_fn is not None:
            try:
                await delete_fn(handle)
            except Exception:
                pass


def stream_safe_for_direct_release(prompt, user_text: str, role: str) -> bool:
    """Allow live token release only for low-risk conversational turns.

    Tool-grounded replies (evidence attached), JSON outputs, specialist/ensemble
    turns, and draft/edit turns retain full pre-delivery verification.
    """
    if role not in {"general", "fast"}:
        return False
    if getattr(prompt, "json_output", False):
        return False
    if getattr(prompt, "evidence", ()):
        return False
    from agent.orchestration.model_service import ModelConversationService

    if ModelConversationService.needs_draft_review(user_text, prompt):
        return False
    from llm.ensemble import should_use_ensemble

    if should_use_ensemble(user_text):
        return False
    return True


async def invoke_token_callback(callback, delta: str) -> None:
    """Invoke a sync or async token callback cleanly."""
    result = callback(delta)
    if inspect.isawaitable(result):
        await result


__all__ = [
    "SentenceBuffer",
    "ThinkTagStripper",
    "ThrottledStreamEditor",
    "invoke_token_callback",
    "stream_safe_for_direct_release",
]
