"""Bounded read-only ReAct execution stages extracted from ChatWorkflow (Phase 4).

Provides a single unified helper for both the pre-routing multi-domain read loop
and the post-routing semantic/anaphoric read-only fallback, eliminating duplicated
session persistence, learning submission, and deduplication boilerplate.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import os
import time
from typing import Any, Callable

logger = logging.getLogger(__name__)


def _react_loop_enabled() -> bool:
    return os.getenv("CURIE_REACT_READ_LOOP", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _finalize_react_response(
    *,
    workflow: Any,
    loop_res: Any,
    mode: str,
    user_text: str,
    user_profile: dict[str, Any],
    platform: str,
    internal_id: str,
    external_chat_id: Any,
    message_id: str,
    dedupe_message_id: str,
    start_time: float,
    trace: Any,
    session_manager_fn: Callable[[], Any],
    semantic_hints: tuple[str, ...] = (),
) -> dict[str, Any]:
    from agent.turn_envelope import is_off_the_record

    react_reply = workflow.response_policy.finalize(
        loop_res.answer, user_text, profile=user_profile
    )
    if not is_off_the_record(user_text):
        sm = session_manager_fn()
        sm.add_message(platform, internal_id, "user", user_text)
        sm.add_message(platform, internal_id, "assistant", react_reply)
        workflow.learning_service.submit(
            internal_id,
            user_text,
            react_reply,
            source_message_id=message_id,
            source_channel=platform,
        )
        workflow.dedupe_cache.set(
            platform,
            str(external_chat_id),
            dedupe_message_id,
            react_reply,
        )
    processing_time = (time.time() - start_time) * 1000
    coordination: dict[str, Any] = {
        "mode": mode,
        "steps": len(loop_res.steps),
        "tools": [s.tool for s in loop_res.steps],
        "planner_turns": loop_res.planner_turns,
        "parallel_batches": loop_res.parallel_batches,
    }
    if semantic_hints:
        coordination["semantic_hints"] = list(semantic_hints)
    return {
        "text": react_reply,
        "timestamp": datetime.now(timezone.utc),
        "model_used": "bounded_read_react",
        "processing_time_ms": round(processing_time, 2),
        "timings_ms": trace.finish(),
        "coordination": coordination,
    }


async def maybe_run_pre_routing_react(
    *,
    workflow: Any,
    user_text: str,
    platform: str,
    internal_id: str,
    external_chat_id: Any,
    message_id: str,
    dedupe_message_id: str,
    start_time: float,
    trace: Any,
    session_manager_fn: Callable[[], Any],
    user_manager: Any,
) -> dict[str, Any] | None:
    """Run bounded multi-domain read-only ReAct before deterministic routing."""
    if not _react_loop_enabled():
        return None
    try:
        from agent.react_loop import BoundedReadAgent, should_invoke_read_loop
        from agent.tooling.contracts import ToolContext
        from agent.tooling.registry import get_runtime_registry

        try:
            recent_history = session_manager_fn().get_recent_history(
                platform, internal_id, limit=6
            )
        except Exception:
            recent_history = []

        if not should_invoke_read_loop(user_text, history=recent_history):
            return None

        user_profile = user_manager.get_user_profile(internal_id) or {}
        react_ctx = ToolContext(
            internal_id=str(internal_id),
            profile=dict(user_profile),
            platform=str(platform),
            approved=False,
        )
        with trace.stage("tool"):
            loop_res = await BoundedReadAgent(get_runtime_registry()).run(
                user_text,
                react_ctx,
                history=recent_history,
            )
        if loop_res.handled and loop_res.answer:
            return _finalize_react_response(
                workflow=workflow,
                loop_res=loop_res,
                mode="bounded_read_react",
                user_text=user_text,
                user_profile=user_profile,
                platform=platform,
                internal_id=internal_id,
                external_chat_id=external_chat_id,
                message_id=message_id,
                dedupe_message_id=dedupe_message_id,
                start_time=start_time,
                trace=trace,
                session_manager_fn=session_manager_fn,
            )
    except Exception as exc:
        logger.debug("Bounded read loop skipped before routing: %s", exc)
    return None


async def maybe_run_semantic_react(
    *,
    workflow: Any,
    user_text: str,
    platform: str,
    internal_id: str,
    external_chat_id: Any,
    message_id: str,
    dedupe_message_id: str,
    start_time: float,
    trace: Any,
    session_manager_fn: Callable[[], Any],
    user_manager: Any,
) -> dict[str, Any] | None:
    """Run zero-keyword semantic & anaphoric read-only ReAct fallback before chat."""
    if not _react_loop_enabled():
        return None
    try:
        from agent.conversation_context import discussion_only
        from agent.react_loop import (
            BoundedReadAgent,
            detect_anaphoric_read_followup,
        )
        from agent.tooling.contracts import ToolContext
        from agent.tooling.registry import get_runtime_registry
        from agent.tooling.semantic_discovery import discover_semantic_tools

        if discussion_only(user_text):
            return None

        try:
            recent_history = session_manager_fn().get_recent_history(
                platform, internal_id, limit=6
            )
        except Exception:
            recent_history = []

        sem_matches = discover_semantic_tools(
            user_text, min_score=0.68, owner_id=str(internal_id)
        )
        hinted = tuple(m.tool_name for m in sem_matches)
        if not hinted and recent_history:
            hinted = detect_anaphoric_read_followup(user_text, recent_history)
        if not hinted:
            return None

        user_profile = user_manager.get_user_profile(internal_id) or {}
        react_ctx = ToolContext(
            internal_id=str(internal_id),
            profile=dict(user_profile),
            platform=str(platform),
            approved=False,
        )
        with trace.stage("tool"):
            loop_res = await BoundedReadAgent(get_runtime_registry()).run(
                user_text,
                react_ctx,
                hinted_tools=hinted,
                history=recent_history,
            )
        if loop_res.handled and loop_res.answer:
            return _finalize_react_response(
                workflow=workflow,
                loop_res=loop_res,
                mode="semantic_read_react",
                user_text=user_text,
                user_profile=user_profile,
                platform=platform,
                internal_id=internal_id,
                external_chat_id=external_chat_id,
                message_id=message_id,
                dedupe_message_id=dedupe_message_id,
                start_time=start_time,
                trace=trace,
                session_manager_fn=session_manager_fn,
                semantic_hints=hinted,
            )
    except Exception as exc:
        logger.debug("Semantic read-only fallback skipped: %s", exc)
    return None


__all__ = [
    "maybe_run_pre_routing_react",
    "maybe_run_semantic_react",
]
