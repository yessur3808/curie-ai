"""Local control capabilities that operate on Curie's own task runtime."""

from __future__ import annotations

from agent.kernel.cancellation import get_cancellation_registry
from agent.tooling.contracts import ToolContext, ToolResult


class EmergencyStopTool:
    name = "emergency_stop"
    read_only = False

    async def execute(self, params, context: ToolContext) -> ToolResult:
        owner_id = str(context.internal_id)
        active_plans = get_cancellation_registry().cancel(owner_id)

        from agent.task_runtime import get_task_runtime
        from memory.local_store import list_durable_tasks

        cancelled_tasks: list[str] = []
        for task in list_durable_tasks(owner_id):
            if task.get("status") in {"completed", "failed", "cancelled", "expired"}:
                continue
            task_id = str(task.get("id") or "")
            if not task_id:
                continue
            get_task_runtime().cancel(owner_id, task_id)
            cancelled_tasks.append(task_id)

        from services.companion import enabled, owner

        pilot_stopped = False
        if enabled("CURIE_PILOT_ENABLED") and owner() and owner_id == owner():
            from services.companion.pilot import latch_stop

            latch_stop()
            pilot_stopped = True

        total = active_plans + len(cancelled_tasks)
        if total:
            text = (
                f"Stopped {total} active task{'s' if total != 1 else ''}. "
                "Anything that had already finished remains recorded."
            )
            verification_status = "verified"
        else:
            text = "Nothing active to stop."
            verification_status = "already_satisfied"
        if pilot_stopped:
            text = (
                text + " " if total else ""
            ) + "Further Mac Pilot steps are blocked."
            verification_status = "verified"
        return ToolResult(
            text,
            {
                "active_plans_signalled": active_plans,
                "durable_tasks_cancelled": cancelled_tasks,
                "verification_status": verification_status,
            },
            "local_task_runtime",
        )


class PilotPreviewTool:
    """Submit proposals to the primary bridge. No authority to approve or execute."""

    name = "mac_pilot_preview"
    read_only = False

    async def execute(self, params, context: ToolContext) -> ToolResult:
        import os
        import httpx
        from services.companion import enabled, owner
        from services.companion.pilot import Plan

        token = os.getenv("CURIE_VOICE_API_TOKEN", "").strip()
        if (
            not enabled("CURIE_PILOT_ENABLED")
            or not owner()
            or context.internal_id != owner()
            or not token
        ):
            raise PermissionError("Pilot unavailable for this owner")
        plan = Plan.model_validate(dict(params))
        port = int(os.getenv("CURIE_COMPANION_PORT", "8010"))
        async with httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=4
        ) as client:
            try:
                response = await client.post(
                    f"http://127.0.0.1:{port}/companion/v1/pilot/plans",
                    headers={"Authorization": f"Bearer {token}"},
                    json=plan.model_dump(exclude_none=True),
                )
            except httpx.HTTPError:
                return ToolResult(
                    "Mac Pilot bridge is unreachable. No Mac actions executed.",
                    {"status": "unavailable"},
                    "mac_pilot_preview",
                )
            if response.status_code >= 400:
                reasons = {
                    401: "Mac Pilot bridge authentication failed.",
                    403: "Mac Pilot preview was refused by policy (disabled, stopped, or app not allowlisted).",
                    422: "Mac Pilot preview was rejected as invalid or sensitive.",
                    429: "Review existing pending Mac Pilot plans before proposing another.",
                }
                return ToolResult(
                    reasons.get(
                        response.status_code,
                        "Mac Pilot preview could not be created.",
                    )
                    + " No Mac actions executed.",
                    {"status": "rejected", "http_status": response.status_code},
                    "mac_pilot_preview",
                )
            preview = response.json()
        data = {key: preview[key] for key in ("id", "steps", "dry_run", "status")}
        message = (
            "Dry run only."
            if plan.dry_run
            else "Review and approve the preview on the paired Mac."
        )
        return ToolResult(
            f"{message} No Mac actions executed.", data, "mac_pilot_preview"
        )
