"""Deterministic control-plane command dispatcher extracted from ChatWorkflow (Phase 4).

Preserves the exact precedence order, ``model_used`` identifiers, and exception
isolation of Curie's 12 deterministic control modules without bloating the core
chat workflow.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import time
from typing import Any

logger = logging.getLogger(__name__)


def _reply(
    text: str, model_used: str, start_time: float | None = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "text": text,
        "timestamp": datetime.now(timezone.utc),
        "model_used": model_used,
    }
    if start_time is not None:
        payload["processing_time_ms"] = round((time.time() - start_time) * 1000, 2)
    return payload


async def dispatch_priority_controls(
    *,
    internal_id: str,
    user_text: str,
    platform: str,
    start_time: float,
    user_manager: Any,
    reply_to_text: str = "",
    reply_to_from_bot: bool | None = None,
    recent_assistant_messages: tuple[str, ...] = (),
) -> dict[str, Any] | None:
    """High-priority owner controls that MUST run before operational intent routing.

    Prevents home_control / observatory / calculator / system_commands from hijacking
    personal memory commands (/memory ...) or natural-language brief/schedule controls
    (e.g. 'Turn off morning weather', 'Change quiet hours to 11pm to 7am').
    """
    owner = str(internal_id)
    stripped = str(user_text or "").strip()
    lowered = stripped.casefold()

    if lowered == "/memory" or lowered.startswith("/memory "):
        try:
            from memory.adaptive import handle_adaptive_command

            mem_reply = handle_adaptive_command(
                owner, stripped, str(platform) if platform else None
            )
            if mem_reply is not None:
                return _reply(mem_reply, "adaptive_learning", start_time)
        except Exception as exc:
            logger.debug("Could not process /memory command: %s", exc)

    if lowered.startswith(("/opensource", "/open-source")):
        try:
            from services.open_source_contributions import handle_open_source_command

            open_source_response = handle_open_source_command(owner, stripped)
            if open_source_response is not None:
                return _reply(open_source_response, "open_source_controls", start_time)
        except (ValueError, PermissionError, RuntimeError) as exc:
            return _reply(
                f"Could not run open-source command: {str(exc)[:240]}",
                "open_source_controls",
                start_time,
            )
        except Exception as exc:
            logger.debug("Could not process open-source controls: %s", exc)

    if lowered.startswith("/autonomy"):
        try:
            from services.bounded_autonomy import handle_bounded_autonomy_command

            autonomy_response = await handle_bounded_autonomy_command(
                owner,
                stripped,
                {
                    **(user_manager.get_user_profile(internal_id) or {}),
                    "_connector": str(platform or "unknown"),
                },
            )
            if autonomy_response is not None:
                return _reply(
                    autonomy_response, "bounded_autonomy_controls", start_time
                )
        except (ValueError, PermissionError, RuntimeError) as exc:
            return _reply(
                f"Could not complete `/autonomy` command: {str(exc)[:240]}",
                "bounded_autonomy_controls",
                start_time,
            )
        except Exception as exc:
            logger.debug("Could not process bounded-autonomy controls: %s", exc)

    if lowered.startswith("/enhance"):
        try:
            from services.self_enhancement import handle_self_enhancement_command

            enhance_response = await handle_self_enhancement_command(
                owner,
                stripped,
                {
                    **(user_manager.get_user_profile(internal_id) or {}),
                    "_connector": str(platform or "unknown"),
                },
            )
            if enhance_response is not None:
                return _reply(enhance_response, "self_enhancement_controls", start_time)
        except (ValueError, PermissionError, RuntimeError) as exc:
            return _reply(
                f"Could not complete `/enhance` command: {str(exc)[:240]}",
                "self_enhancement_controls",
                start_time,
            )
        except Exception as exc:
            logger.debug("Could not process self-enhancement controls: %s", exc)

    if lowered.startswith(("/autolearn", "/autonomous-learning")):
        try:
            from services.autonomous_learning import handle_autonomous_learning_command

            autonomous_response = handle_autonomous_learning_command(owner, stripped)
            if autonomous_response is not None:
                return _reply(
                    autonomous_response, "autonomous_learning_controls", start_time
                )
        except Exception as exc:
            logger.debug("Could not process autonomous-learning controls: %s", exc)

    if lowered.startswith("/aiscout"):
        try:
            from services.ai_scout import controls as ai_scout_controls

            scout_response = ai_scout_controls(owner, stripped)
            if scout_response is not None:
                return _reply(scout_response, "ai_scout_controls", start_time)
        except Exception as exc:
            logger.debug("Could not process AI scout controls: %s", exc)

    try:
        from services.proactive_policy import (
            handle_proactive_command,
            handle_targeted_brief_control,
        )

        proactive_response = handle_proactive_command(owner, stripped)
        if proactive_response is not None:
            return _reply(proactive_response, "proactive_controls", start_time)

        brief_response = handle_targeted_brief_control(
            owner,
            stripped,
            reply_to_text=reply_to_text,
            reply_to_from_bot=reply_to_from_bot,
            recent_assistant_messages=recent_assistant_messages,
        )
        if brief_response is not None:
            return _reply(brief_response, "brief_controls", start_time)
    except Exception as exc:
        logger.debug("Could not process priority proactive controls: %s", exc)

    return None


async def dispatch_deterministic_controls(
    *,
    internal_id: str,
    user_text: str,
    platform: str,
    start_time: float,
    user_manager: Any,
    reply_to_text: str = "",
    reply_to_from_bot: bool | None = None,
    recent_assistant_messages: tuple[str, ...] = (),
) -> dict[str, Any] | None:
    """Run deterministic control handlers in strict priority order.

    Returns a complete workflow response dict if any control command matched,
    otherwise ``None`` so the turn continues to normal routing/chat.
    """
    owner = str(internal_id)

    try:
        from services.personal_ops import handle_personal_ops_command
        from services.research_presentation import requested_sources

        source_response = requested_sources(owner, user_text)
        if source_response is not None:
            return _reply(source_response, "research_sources")

        personal_response = handle_personal_ops_command(owner, user_text)
        if personal_response is not None:
            return _reply(personal_response, "personal_ops_controls", start_time)
    except Exception as exc:
        logger.debug("Could not process personal operations controls: %s", exc)

    try:
        from services.audit import handle_audit_command

        audit_response = handle_audit_command(owner, user_text)
        if audit_response is not None:
            return _reply(audit_response, "audit_controls", start_time)
    except Exception as exc:
        logger.debug("Could not process audit controls: %s", exc)

    try:
        from services.security import handle_security_command

        security_response = handle_security_command(owner, user_text)
        if security_response is not None:
            return _reply(security_response, "security_privacy_controls", start_time)
    except Exception as exc:
        logger.debug("Could not process security/privacy controls: %s", exc)

    try:
        from services.open_source_contributions import handle_open_source_command

        open_source_response = handle_open_source_command(owner, user_text)
        if open_source_response is not None:
            return _reply(open_source_response, "open_source_controls", start_time)
    except Exception as exc:
        logger.debug("Could not process open-source controls: %s", exc)

    try:
        from services.bounded_autonomy import handle_bounded_autonomy_command

        autonomy_response = await handle_bounded_autonomy_command(
            owner,
            user_text,
            {
                **(user_manager.get_user_profile(internal_id) or {}),
                "_connector": str(platform or "unknown"),
            },
        )
        if autonomy_response is not None:
            return _reply(autonomy_response, "bounded_autonomy_controls", start_time)
    except (ValueError, PermissionError, RuntimeError) as exc:
        if user_text.strip().casefold().startswith("/autonomy"):
            return _reply(
                f"Could not complete `/autonomy` command: {str(exc)[:240]}",
                "bounded_autonomy_controls",
                start_time,
            )
    except Exception as exc:
        logger.debug("Could not process bounded-autonomy controls: %s", exc)

    try:
        from services.self_enhancement import handle_self_enhancement_command

        enhance_response = await handle_self_enhancement_command(
            owner,
            user_text,
            {
                **(user_manager.get_user_profile(internal_id) or {}),
                "_connector": str(platform or "unknown"),
            },
        )
        if enhance_response is not None:
            return _reply(enhance_response, "self_enhancement_controls", start_time)
    except (ValueError, PermissionError, RuntimeError) as exc:
        if user_text.strip().casefold().startswith("/enhance"):
            return _reply(
                f"Could not complete `/enhance` command: {str(exc)[:240]}",
                "self_enhancement_controls",
                start_time,
            )
    except Exception as exc:
        logger.debug("Could not process self-enhancement controls: %s", exc)

    try:
        from services.self_diagnostics import handle_diagnostics_command
        from services.self_recovery import handle_recovery_command

        recovery_response = handle_recovery_command(user_text)
        if recovery_response is not None:
            return _reply(recovery_response, "self_recovery", start_time)

        diagnostic_response = handle_diagnostics_command(user_text, owner_id=owner)
        if diagnostic_response is not None:
            return _reply(diagnostic_response, "self_diagnostics", start_time)
    except Exception as exc:
        logger.debug("Could not process self-diagnostics controls: %s", exc)

    try:
        from services.resource_governor import handle_resource_budget_command

        budget_response = handle_resource_budget_command(user_text, owner_id=owner)
        if budget_response is not None:
            return _reply(budget_response, "resource_governor", start_time)
    except Exception as exc:
        logger.debug("Could not process resource-budget controls: %s", exc)

    try:
        from services.runtime_health import handle_health_command

        health_response = handle_health_command(user_text, workflow_ready=True)
        if health_response is not None:
            return _reply(health_response, "runtime_health", start_time)
    except Exception as exc:
        logger.debug("Could not process health controls: %s", exc)

    try:
        from contracts.catalog import handle_capabilities_command

        capability_response = handle_capabilities_command(user_text)
        if capability_response is not None:
            return _reply(capability_response, "capability_discovery", start_time)
    except Exception as exc:
        logger.debug("Could not process capability discovery: %s", exc)

    try:
        from services.ai_scout import controls as ai_scout_controls

        scout_response = ai_scout_controls(owner, user_text)
        if scout_response is not None:
            return _reply(scout_response, "ai_scout_controls", start_time)
    except Exception as exc:
        logger.debug("Could not process AI scout controls: %s", exc)

    try:
        from services.proactive_policy import (
            handle_proactive_command,
            handle_targeted_brief_control,
        )

        proactive_response = handle_proactive_command(owner, user_text)
        if proactive_response is not None:
            return _reply(proactive_response, "proactive_controls", start_time)

        brief_response = handle_targeted_brief_control(
            owner,
            user_text,
            reply_to_text=reply_to_text,
            reply_to_from_bot=reply_to_from_bot,
            recent_assistant_messages=recent_assistant_messages,
        )
        if brief_response is not None:
            return _reply(brief_response, "brief_controls", start_time)
    except Exception as exc:
        logger.debug("Could not process proactive controls: %s", exc)

    try:
        from services.autonomous_learning import handle_autonomous_learning_command

        autonomous_response = handle_autonomous_learning_command(owner, user_text)
        if autonomous_response is not None:
            return _reply(
                autonomous_response, "autonomous_learning_controls", start_time
            )
    except Exception as exc:
        logger.debug("Could not process autonomous-learning controls: %s", exc)

    return None


__all__ = ["dispatch_deterministic_controls"]
