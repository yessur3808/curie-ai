"""One Mac, one active plan. The server never executes Accessibility calls."""

from datetime import datetime, timedelta, timezone
import json
import os
import re
import secrets
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from agent.turn_envelope import contains_secret
from memory.repositories import get_repositories
from services.action_previews import preview_store
from utils.instance_paths import assistant_state_dir
from utils.redaction import secret_markers

from . import enabled, owner

ACTION = "mac_pilot"
CONNECTOR = "mac-companion"

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 '\u2019.\u2026:()%/-]{0,63}$")
_CARD_CANDIDATE_RE = re.compile(r"(?:\d[ -]*?){13,19}")
_PILOT_SENSITIVE_RE = re.compile(
    r"\b(?:password|passwd|passphrase|passcode|pin\s*code|cvv|cvc|"
    r"security\s*code|card\s*verification|2fa|mfa|otp|one[- ]time\s*(?:code|password)|"
    r"authenticator\s*code|social\s*security|ssn|axsecuretextfield|secure\s*field)\b|"
    r"\bnvapi-[A-Za-z0-9_-]{16,}\b",
    re.I,
)


def _is_luhn_card(text: str) -> bool:
    for match in _CARD_CANDIDATE_RE.finditer(text):
        digits = [int(ch) for ch in match.group(0) if ch.isdigit()]
        if not 13 <= len(digits) <= 19:
            continue
        total = 0
        double = False
        for digit in reversed(digits):
            val = digit * 2 if double else digit
            if val > 9:
                val -= 9
            total += val
            double = not double
        if total % 10 == 0:
            return True
    return False


def is_sensitive_pilot_text(value: str) -> bool:
    """Hard refusal for passwords, payment cards, CVVs, OTPs, and secrets."""
    raw = str(value or "")
    if _CONTROL_CHARS_RE.search(raw):
        return True
    if _is_luhn_card(raw):
        return True
    if _PILOT_SENSITIVE_RE.search(raw):
        return True
    if contains_secret(raw):
        return True
    if secret_markers(raw):
        return True
    return False


class Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Step(Strict):
    app: str = Field(pattern=r"^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$", max_length=150)
    action: Literal["focus", "press", "screenshot", "type"]
    target: str | None = Field(default=None, max_length=64)
    text: str | None = Field(default=None, min_length=1, max_length=280)

    @model_validator(mode="after")
    def validate_step(self):
        needs_target = self.action in {"press", "type"}
        if needs_target != (self.target is not None):
            raise ValueError("Only press and type require an exact UI target")
        if (self.action == "type") != (self.text is not None):
            raise ValueError("Only type accepts a text payload")
        if self.target is not None:
            if (
                not _TARGET_RE.fullmatch(self.target)
                or self.target != self.target.strip()
                or "  " in self.target
                or is_sensitive_pilot_text(self.target)
            ):
                raise ValueError("Invalid or sensitive UI target")
        if self.text is not None:
            if not self.text.strip() or is_sensitive_pilot_text(self.text):
                raise ValueError("Sensitive text entry refused")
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
    text_consent: bool = False


class Next(Reference):
    index: int = Field(ge=0, lt=8)


class Result(Reference):
    outcome: Literal["completed", "failed", "stopped"]


def _apps():
    return sorted(set(os.getenv("CURIE_PILOT_APPS", "").replace(",", " ").split()))


def _text_apps():
    return sorted(set(os.getenv("CURIE_PILOT_TEXT_APPS", "").replace(",", " ").split()))


def _execution_lease_seconds() -> int:
    raw = os.getenv("CURIE_PILOT_EXECUTION_LEASE_SECONDS", "60").strip()
    try:
        value = int(raw)
    except ValueError:
        return 60
    return max(10, min(120, value))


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

    def _sync_external_stop(self):
        if os.path.lexists(_stop_file()):
            if not self.stopped or self.active or self.pending:
                self.pending.clear()
                self.active = None
                self.stopped = True
                self.epoch = secrets.token_hex(16)

    def pending_plans(self):
        self._sync_external_stop()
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
        self._sync_external_stop()
        return {
            "enabled": enabled("CURIE_PILOT_ENABLED"),
            "stopped": self.stopped,
            "apps": _apps(),
            "text_entry_enabled": enabled("CURIE_PILOT_TEXT_ENTRY_ENABLED"),
            "text_apps": _text_apps(),
            "pending_count": len(self.pending) if not self.stopped else 0,
            "active_plan_id": (
                self.active["id"] if self.active and not self._expired() else None
            ),
        }

    def _guard(self, steps):
        state = self.status()
        if not state["enabled"] or state["stopped"]:
            raise HTTPException(403, "Pilot disabled or stopped")
        if any(step["app"] not in state["apps"] for step in steps):
            _audit("policy_denial")
            raise HTTPException(403, "App not allowed")
        for step in steps:
            if step.get("action") == "type":
                if not state["text_entry_enabled"]:
                    _audit("policy_denial", reason="text_entry_disabled")
                    raise HTTPException(403, "Pilot text entry disabled")
                if step["app"] not in state["text_apps"]:
                    _audit("policy_denial", reason="text_app_not_allowed")
                    raise HTTPException(403, "App not allowed for text entry")
                if is_sensitive_pilot_text(step.get("target") or "") or (
                    is_sensitive_pilot_text(step.get("text") or "")
                ):
                    _audit("sensitive_input_refused")
                    raise HTTPException(403, "Sensitive text entry refused")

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
        self._sync_external_stop()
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
            if any(s["action"] == "type" for s in steps) and not decision.text_consent:
                raise HTTPException(403, "Separate text-entry consent required")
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
        lease_expires = (
            datetime.now(timezone.utc) + timedelta(seconds=_execution_lease_seconds())
        ).isoformat()
        _audit(
            "authorized",
            plan_id=decision.id,
            screenshot_consent=decision.screenshot_consent,
            text_consent=decision.text_consent,
        )
        authorized = {
            "id": expected["id"],
            "payload_hash": expected["payload_hash"],
            "expires_at": lease_expires,
        }
        self.active = dict(authorized, steps=steps, index=0)
        return dict(authorized, steps=steps, status="authorized")

    def _expired(self):
        return datetime.fromisoformat(self.active["expires_at"]) <= datetime.now(
            timezone.utc
        )

    def _current(self, plan_id):
        self._sync_external_stop()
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
