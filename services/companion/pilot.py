"""One Mac, one active plan. The server never executes Accessibility calls."""

from datetime import datetime, timezone
import json
import os
import secrets
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from memory.repositories import get_repositories
from services.action_previews import preview_store
from utils.instance_paths import assistant_state_dir

from . import enabled, owner

ACTION = "mac_pilot"
CONNECTOR = "mac-companion"


class Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Step(Strict):
    app: str = Field(pattern=r"^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$", max_length=150)
    action: Literal["focus", "press", "screenshot"]
    target: str | None = Field(
        default=None, pattern=r"^[a-zA-Z]+( [a-zA-Z]+)*$", max_length=64
    )

    @model_validator(mode="after")
    def exact_target(self):
        if (self.action == "press") != (self.target is not None):
            raise ValueError("Only press requires an exact button title")
        return self


class Plan(Strict):
    steps: list[Step] = Field(min_length=1, max_length=8)
    dry_run: bool = True


class Reference(Strict):
    id: str = Field(pattern=r"^[0-9a-f]{16}$")


class Decision(Reference):
    payload_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    approval_token: str = Field(pattern=r"^[0-9a-f]{8}$")
    approve: bool
    screenshot_consent: bool = False


class Next(Reference):
    index: int = Field(ge=0, lt=8)


class Result(Reference):
    outcome: Literal["completed", "failed", "stopped"]


def _apps():
    return sorted(set(os.getenv("CURIE_PILOT_APPS", "").replace(",", " ").split()))


def _stop_file():
    return assistant_state_dir() / "pilot.stopped"


def latch_stop():
    """Shared by the agent emergency-stop tool and the primary bridge."""
    path = _stop_file()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.touch(mode=0o600)
    _audit("stopped")


def _audit(status, **fields):
    get_repositories().audits.append(owner(), ACTION, status, fields)


class Pilot:
    """Serialize transitions on the single primary bridge's event loop."""

    def __init__(self):
        self.epoch = secrets.token_hex(16)
        self.active = None
        self.stopped = False
        self.pending = {}

    def pending_plans(self):
        now = datetime.now(timezone.utc)
        self.pending = {
            key: value
            for key, value in self.pending.items()
            if datetime.fromisoformat(value["expires_at"]) > now
        }
        state = self.status()
        if not state["enabled"] or state["stopped"]:
            return []
        return list(self.pending.values())

    def status(self):
        return {
            "enabled": enabled("CURIE_PILOT_ENABLED"),
            "stopped": self.stopped or os.path.lexists(_stop_file()),
            "apps": _apps(),
        }

    def _guard(self, steps):
        state = self.status()
        if not state["enabled"] or state["stopped"]:
            raise HTTPException(403, "Pilot disabled or stopped")
        if any(step["app"] not in state["apps"] for step in steps):
            _audit("policy_denial")
            raise HTTPException(403, "App not allowed")

    def preview(self, plan):
        steps = plan.model_dump(exclude_none=True)["steps"]
        self._guard(steps)
        if not plan.dry_run and len(self.pending_plans()) >= 4:
            raise HTTPException(429, "Review pending plans first")
        preview = preview_store.create(
            owner(),
            action=ACTION,
            payload={"steps": steps, "epoch": self.epoch, "dry_run": plan.dry_run},
            summary="Review exact Mac actions",
            exact_changes=json.dumps(steps),
            ttl_minutes=2,
        )
        result = {k: preview[k] for k in ("id", "payload_hash", "expires_at")}
        _audit(
            "dry-run" if plan.dry_run else "preview",
            plan_id=result["id"],
            count=len(steps),
        )
        if plan.dry_run:
            preview_store.discard(owner(), result["id"])
            return dict(result, steps=steps, dry_run=True, status="dry-run")
        token = get_repositories().approvals.create(
            owner(),
            {
                "action": ACTION,
                "params": result,
                "authorization": {"connector": CONNECTOR},
            },
            ttl_minutes=2,
        )
        self.pending[result["id"]] = dict(
            result,
            steps=steps,
            dry_run=False,
            status="approval-needed",
            approval_token=token,
        )
        return self.pending[result["id"]]

    def decide(self, decision):
        record = self.pending.get(decision.id)
        if not record or not secrets.compare_digest(
            record["approval_token"], decision.approval_token
        ):
            _audit("approval_failure")
            raise HTTPException(409, "Unknown or spent approval")
        try:
            preview = preview_store.load(
                owner(),
                decision.id,
                expected_hash=decision.payload_hash,
                expected_action=ACTION,
            )
        except (ValueError, PermissionError) as exc:
            _audit("approval_failure")
            raise HTTPException(409, "Invalid or expired preview") from exc
        payload = preview["payload"]
        if payload["epoch"] != self.epoch or payload["dry_run"]:
            raise HTTPException(409, "Plan no longer valid")
        steps = payload["steps"]
        self._guard(steps)
        if decision.approve:
            if self.active and not self._expired():
                raise HTTPException(409, "Finish the active plan first")
            if (
                any(s["action"] == "screenshot" for s in steps)
                and not decision.screenshot_consent
            ):
                raise HTTPException(403, "Separate screenshot consent required")
        pending = get_repositories().approvals.consume(
            owner(), decision.approval_token, decision.approve, connector=CONNECTOR
        )
        expected = {k: preview[k] for k in ("id", "payload_hash", "expires_at")}
        if (
            not pending
            or pending["action"] != ACTION
            or pending["params"] != expected
            or preview["id"] != decision.id
        ):
            _audit("approval_failure")
            raise HTTPException(409, "Invalid or spent approval")
        self.pending.pop(decision.id)
        preview_store.consume(owner(), decision.id, expected_hash=decision.payload_hash)
        if not decision.approve:
            _audit("rejected", plan_id=decision.id)
            return {"id": decision.id, "status": "rejected"}
        _audit(
            "authorized",
            plan_id=decision.id,
            screenshot_consent=decision.screenshot_consent,
        )
        self.active = dict(expected, steps=steps, index=0)
        return dict(expected, steps=steps, status="authorized")

    def _expired(self):
        return datetime.fromisoformat(self.active["expires_at"]) <= datetime.now(
            timezone.utc
        )

    def _current(self, plan_id):
        if not self.active or self.active["id"] != plan_id or self._expired():
            raise HTTPException(409, "No matching live authorization")
        self._guard(self.active["steps"])
        return self.active

    def next_step(self, request):
        active = self._current(request.id)
        if request.index != active["index"] or request.index >= len(active["steps"]):
            raise HTTPException(409, "Step unavailable")
        step = active["steps"][request.index]
        _audit(
            "released",
            plan_id=request.id,
            index=request.index,
            operation=step["action"],
            app=step["app"],
        )
        self._current(request.id)  # Stop may have arrived during the audit write.
        active["index"] += 1
        return {"id": request.id, "index": request.index, "step": step}

    def finish(self, result):
        active = self._current(result.id)
        if result.outcome == "completed" and active["index"] != len(active["steps"]):
            raise HTTPException(409, "Unreleased steps remain")
        self.active = None
        _audit("client_report", plan_id=result.id, outcome=result.outcome)
        return {"status": "reported", "outcome": result.outcome}

    def stop(self):
        self.pending.clear()
        self.stopped = True
        self.active = None
        self.epoch = secrets.token_hex(16)
        latch_stop()
        return self.status()

    def reset(self):
        self.pending.clear()
        self.active = None
        self.epoch = secrets.token_hex(16)
        _audit("reset")
        _stop_file().unlink(missing_ok=True)
        self.stopped = False
        return self.status()
