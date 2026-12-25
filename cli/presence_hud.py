"""Local Web Presence HUD & isolated contract adapter server for Curie AI.

Serves the low-resource Presence HUD (`web/presence/`) covering:
  1. Wake Word + local owner Voice ID enrollment & verification UX
  2. Always-on-top Orb & HUD presence (7 states, live transcript, reduced motion)
  3. macOS Pilot companion plan preview, approval gate, emergency stop, dry-run & audit log
  4. Optional free Cloud Fast Lane (NVIDIA Nemotron / OpenRouter free) settings & privacy router

Run with::

    curie presence                      # start local HUD on 127.0.0.1 and open browser
    curie presence --no-open --port 8765
    curie presence --backend-url http://127.0.0.1:8000

All three opt-in capabilities default OFF (`wake_listening`, `pilot_enabled`,
`cloud_fast_lane`). Plaintext API keys are strictly rejected.
"""

from __future__ import annotations

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import re
import socket
import threading
import time
from typing import Any
from urllib.parse import urlsplit
import urllib.request
import webbrowser

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_PRESENCE_DIR = REPO_ROOT / "web" / "presence"

PRESENCE_STATES = frozenset(
    {
        "idle",
        "listening",
        "thinking",
        "speaking",
        "tool_running",
        "approval_needed",
        "error",
    }
)

STATIC_FILES: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/state.js": ("state.js", "application/javascript; charset=utf-8"),
    "/contract_adapter.js": (
        "contract_adapter.js",
        "application/javascript; charset=utf-8",
    ),
    "/orb_renderer.js": ("orb_renderer.js", "application/javascript; charset=utf-8"),
}

_FORBIDDEN_SECRET_FIELDS = frozenset(
    {
        "api_key",
        "apikey",
        "nvidia_api_key",
        "openrouter_api_key",
        "secret",
        "token",
        "plaintext_key",
    }
)

_SENSITIVE_INPUT_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "password_field",
        re.compile(
            r"\b(password|passwd|passphrase|pin\s*code|secret\s*key|login\s*code)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "cvv_or_security_code",
        re.compile(
            r"\b(cvv|cvc|security\s*code|card\s*verification)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "otp_or_mfa",
        re.compile(
            r"\b(2fa|mfa|otp|one[- ]time\s*(?:code|password)|authenticator\s*code)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "private_key_or_token",
        re.compile(
            r"(-----BEGIN [A-Z ]*PRIVATE KEY-----|sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|nvapi-[A-Za-z0-9_-]{16,})",
            re.IGNORECASE,
        ),
    ),
)

_CARD_CANDIDATE_RE = re.compile(r"(?:\d[ -]*?){13,19}")

_SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
        "base-uri 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
}

_MAX_REQUEST_BODY_BYTES = 65_536


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_luhn_payment_card(text: str) -> bool:
    for match in _CARD_CANDIDATE_RE.finditer(str(text or "")):
        digits = "".join(ch for ch in match.group(0) if ch.isdigit())
        if not 13 <= len(digits) <= 19:
            continue
        total = 0
        double = False
        for ch in reversed(digits):
            d = ord(ch) - 48
            if double:
                d *= 2
                if d > 9:
                    d -= 9
            total += d
            double = not double
        if total % 10 == 0:
            return True
    return False


def check_pilot_sensitive_input(
    *, text: str = "", target_role: str = "", target_label: str = ""
) -> dict[str, Any]:
    """Refuse typing into secure fields or typing passwords, cards, OTPs, or secrets."""
    role_lower = str(target_role or "").strip().casefold()
    if "secure" in role_lower or role_lower == "axsecuretextfield":
        return {
            "refused": True,
            "reason": "secure_text_field",
            "message": "Refused: Pilot will never type into macOS secure/password fields (AXSecureTextField).",
        }
    if _is_luhn_payment_card(text):
        return {
            "refused": True,
            "reason": "payment_card_luhn",
            "message": "Refused: Pilot will never type payment card numbers.",
        }
    combined = f"{target_label} {text}"
    for reason, pattern in _SENSITIVE_INPUT_RULES:
        if pattern.search(combined):
            return {
                "refused": True,
                "reason": reason,
                "message": f"Refused: sensitive input blocked ({reason.replace('_', ' ')}).",
            }
    return {
        "refused": False,
        "reason": None,
        "message": "Input passed sensitive-field screen.",
    }


def _contains_forbidden_secret_field(payload: Any) -> bool:
    if isinstance(payload, dict):
        for key, value in payload.items():
            if str(key).strip().casefold() in _FORBIDDEN_SECRET_FIELDS:
                return True
            if _contains_forbidden_secret_field(value):
                return True
    elif isinstance(payload, list):
        return any(_contains_forbidden_secret_field(item) for item in payload)
    return False


def _validate_backend_url(url: str | None) -> str | None:
    if not url:
        return None
    raw = str(url).strip().rstrip("/")
    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("backend_url must be an http:// or https:// URL")
    host = parsed.hostname.casefold()
    is_loopback = host in {"127.0.0.1", "localhost", "::1"}
    is_tailscale = host.endswith(".ts.net") or host.startswith("100.")
    if not (is_loopback or (parsed.scheme == "https" and is_tailscale)):
        raise ValueError(
            "backend_url must target loopback (127.0.0.1/localhost) or HTTPS Tailscale (*.ts.net / 100.x)"
        )
    return raw


class PresenceAdapterState:
    """Thread-safe local presence state and isolated contract adapter."""

    def __init__(
        self,
        *,
        state_dir: Path | None = None,
        backend_url: str | None = None,
        reduced_motion: bool = False,
    ) -> None:
        self._lock = threading.RLock()
        self._subscribers: set[queue.Queue[dict[str, Any]]] = set()
        self.state_dir = state_dir or (Path.home() / ".curie" / "presence")
        self.backend_url = _validate_backend_url(backend_url)
        self.adapter_mode = "live" if self.backend_url else "mock"

        now = _now_iso()
        self._state: dict[str, Any] = {
            "adapterMode": self.adapter_mode,
            "backendUrl": self.backend_url,
            "connected": True,
            "lastEventAt": now,
            "presence": {
                "state": "idle",
                "previousState": "idle",
                "statusText": "Curie is standing by (local-first).",
                "activeTool": None,
                "errorDetail": None,
                "reducedMotion": bool(reduced_motion),
                "alwaysOnTopPinned": True,
                "compactMode": False,
            },
            "flags": {
                "wake_listening": False,
                "pilot_enabled": False,
                "cloud_fast_lane": False,
            },
            "wake": {
                "enabled": False,
                "wakePhrase": "Curie",
                "pushToTalkActive": False,
                "listeningVisible": False,
                "cloudAudioPolicy": "forbidden_local_only",
                "voiceIdEnrolled": False,
                "ownerLabel": "Owner",
                "voiceprintPath": str(self._voiceprint_path()),
                "voiceprintUpdatedAt": None,
                "enrollmentStep": 0,
                "enrollmentSamples": [],
                "threshold": 0.78,
                "lastVerification": None,
                "rejectionLog": [],
            },
            "pilot": {
                "enabled": False,
                "companionConnected": False,
                "companionHost": "macbook.tailnet.ts.net (unpaired)",
                "channelTransport": "authenticated_local_or_tailscale",
                "ubuntuDirectControl": False,
                "accessibilityGranted": False,
                "visionConsentEnabled": False,
                "dryRunMode": True,
                "emergencyStopActive": False,
                "appAllowlist": ["Notes", "Calendar", "Safari", "Terminal"],
                "pendingPlans": [
                    {
                        "plan_id": "pilot-demo-01",
                        "preview_id": "a1b2c3d4e5f60718",
                        "payload_hash": "sha256:9f4b2c7d8e1a6b3f",
                        "title": "Open Calendar and draft tomorrow standup note",
                        "app": "Notes",
                        "risk": "mutating",
                        "requires_approval": True,
                        "uses_vision": False,
                        "dry_run": True,
                        "status": "pending_approval",
                        "created_at": now,
                        "steps": [
                            {
                                "index": 1,
                                "action": "focus_app",
                                "target": "Notes (AXApplication)",
                                "mutating": False,
                                "detail": "Bring allowlisted app Notes to foreground via AXUIElement.",
                            },
                            {
                                "index": 2,
                                "action": "type_text",
                                "target": 'AXTextArea ("Daily Standup")',
                                "mutating": True,
                                "detail": "Insert 3 bullet points (screened: no passwords/cards).",
                            },
                        ],
                    }
                ],
                "auditLog": [
                    {
                        "id": "aud-init",
                        "timestamp": now,
                        "event": "pilot_initialized",
                        "outcome": "disabled_by_default",
                        "detail": "Pilot defaults OFF with Dry-Run ON. Ubuntu host cannot directly control macOS.",
                    }
                ],
            },
            "cloud": {
                "enabled": False,
                "kill_switch": False,
                "selected_providers": [],
                "rate_limited": False,
                "activeDisclosure": {
                    "route": "local",
                    "provider": "Curie Local Runtime",
                    "model": "local GGUF",
                    "disclosedAt": now,
                    "fallbackReason": None,
                },
                "vaultStatus": {
                    "backend": "curie_vault",
                    "plaintextFilesForbidden": True,
                    "keysConfigured": {
                        "nvidia_nim": False,
                        "openrouter": False,
                    },
                },
                "metrics": {
                    "localAvgMs": 420,
                    "localP95Ms": 780,
                    "cloudAvgMs": None,
                    "cloudP95Ms": None,
                    "cloudTurns": 0,
                    "localTurns": 1,
                    "rateLimitFallbacks": 0,
                    "privacyBlocks": 0,
                },
            },
        }

    def _voiceprint_path(self) -> Path:
        return self.state_dir / "voiceprints" / "owner.vp.json"

    def _persist_owner_voiceprint_stub(self) -> None:
        vp_path = self._voiceprint_path()
        vp_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(vp_path.parent, 0o700)
        payload = {
            "schema_version": 1,
            "owner": self._state["wake"]["ownerLabel"],
            "wake_phrase": self._state["wake"]["wakePhrase"],
            "sample_count": len(self._state["wake"]["enrollmentSamples"]),
            "cloud_audio_policy": "forbidden_local_only",
            "enrolled_at": _now_iso(),
        }
        tmp = vp_path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2)
            os.chmod(tmp, 0o600)
            os.replace(tmp, vp_path)
            os.chmod(vp_path, 0o600)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)

    def _delete_owner_voiceprint_stub(self) -> None:
        vp_path = self._voiceprint_path()
        if vp_path.exists():
            vp_path.unlink(missing_ok=True)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._state))

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=64)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def _broadcast(self, event_type: str, data: dict[str, Any]) -> None:
        envelope = {"type": event_type, "timestamp": _now_iso(), "data": data}
        with self._lock:
            self._state["lastEventAt"] = envelope["timestamp"]
            dead: list[queue.Queue[dict[str, Any]]] = []
            for sub in self._subscribers:
                try:
                    sub.put_nowait(envelope)
                except queue.Full:
                    dead.append(sub)
            for sub in dead:
                self._subscribers.discard(sub)

    def transition_presence(self, payload: dict[str, Any]) -> dict[str, Any]:
        next_state = str(payload.get("state") or "").strip()
        if next_state not in PRESENCE_STATES:
            raise ValueError(f"Unsupported presence state: {next_state}")
        with self._lock:
            prev = self._state["presence"]["state"]
            self._state["presence"]["previousState"] = prev
            self._state["presence"]["state"] = next_state
            if payload.get("statusText"):
                self._state["presence"]["statusText"] = str(payload["statusText"])[:240]
            self._state["presence"]["activeTool"] = (
                str(payload.get("activeTool"))[:120]
                if next_state == "tool_running" and payload.get("activeTool")
                else None
            )
            self._state["presence"]["errorDetail"] = (
                str(payload.get("errorDetail"))[:240]
                if next_state == "error" and payload.get("errorDetail")
                else None
            )
            self._state["wake"]["listeningVisible"] = next_state == "listening"
            result = dict(self._state["presence"])
        self._broadcast("presence.state", result)
        return result

    def update_wake_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            wake = self._state["wake"]
            if "wakePhrase" in payload:
                cleaned = str(payload["wakePhrase"]).strip()[:32]
                wake["wakePhrase"] = cleaned or "Curie"
            if "enabled" in payload:
                want_enabled = bool(payload["enabled"])
                if want_enabled and not wake["voiceIdEnrolled"]:
                    raise ValueError(
                        "Cannot enable wake listening before local owner Voice ID enrollment"
                    )
                wake["enabled"] = want_enabled
                self._state["flags"]["wake_listening"] = want_enabled
            result = dict(wake)
        self._broadcast("snapshot", {"wake": result, "flags": self._state["flags"]})
        return result

    def record_wake_enrollment(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            wake = self._state["wake"]
            sample = {
                "index": len(wake["enrollmentSamples"]) + 1,
                "phrase": str(payload.get("phrase") or "")[:120],
                "durationMs": int(payload.get("durationMs") or 1750),
                "qualityScore": float(payload.get("qualityScore") or 0.92),
                "capturedLocally": True,
                "timestamp": _now_iso(),
            }
            wake["enrollmentSamples"] = (wake["enrollmentSamples"] + [sample])[:3]
            wake["enrollmentStep"] = len(wake["enrollmentSamples"])
            if len(wake["enrollmentSamples"]) >= 3:
                wake["voiceIdEnrolled"] = True
                wake["voiceprintUpdatedAt"] = _now_iso()
                self._persist_owner_voiceprint_stub()
            result = dict(wake)
        self._broadcast("snapshot", {"wake": result})
        return result

    def reset_wake_voiceprint(self) -> dict[str, Any]:
        with self._lock:
            wake = self._state["wake"]
            wake["enabled"] = False
            wake["voiceIdEnrolled"] = False
            wake["voiceprintUpdatedAt"] = None
            wake["enrollmentStep"] = 0
            wake["enrollmentSamples"] = []
            wake["lastVerification"] = None
            self._state["flags"]["wake_listening"] = False
            self._delete_owner_voiceprint_stub()
            result = dict(wake)
        self._broadcast("snapshot", {"wake": result, "flags": self._state["flags"]})
        return result

    def verify_wake_speaker(self, payload: dict[str, Any]) -> dict[str, Any]:
        speaker_type = str(payload.get("speakerType") or "unknown")
        score = float(payload.get("score") or 0.0)
        phrase = str(payload.get("phraseHeard") or self._state["wake"]["wakePhrase"])
        with self._lock:
            wake = self._state["wake"]
            threshold = float(wake["threshold"])
            accepted = (
                bool(wake["voiceIdEnrolled"])
                and speaker_type == "owner"
                and score >= threshold
            )
            if not wake["voiceIdEnrolled"]:
                reason = "voiceprint_not_enrolled"
            elif speaker_type == "media":
                reason = "media_playback_rejected"
            elif speaker_type != "owner":
                reason = "non_owner_voice_rejected"
            elif score < threshold:
                reason = "similarity_below_threshold"
            else:
                reason = "owner_verified"

            record = {
                "timestamp": _now_iso(),
                "speakerType": speaker_type,
                "score": score,
                "threshold": threshold,
                "phraseHeard": phrase,
                "accepted": accepted,
                "reason": reason,
                "cloudAudioSent": False,
            }
            wake["lastVerification"] = record
            if not accepted:
                wake["rejectionLog"] = ([record] + wake["rejectionLog"])[:20]
        self._broadcast("wake.detected" if accepted else "wake.rejected", record)
        return record

    def _append_pilot_audit(self, event: str, outcome: str, detail: str) -> None:
        entry = {
            "id": f"aud-{int(time.time() * 1000)}",
            "timestamp": _now_iso(),
            "event": event,
            "outcome": outcome,
            "detail": detail,
        }
        self._state["pilot"]["auditLog"] = ([entry] + self._state["pilot"]["auditLog"])[
            :50
        ]

    def update_pilot_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            pilot = self._state["pilot"]
            if "enabled" in payload:
                pilot["enabled"] = bool(payload["enabled"]) and not bool(
                    pilot["emergencyStopActive"]
                )
            if "dryRunMode" in payload:
                pilot["dryRunMode"] = bool(payload["dryRunMode"])
            if "visionConsentEnabled" in payload:
                pilot["visionConsentEnabled"] = bool(payload["visionConsentEnabled"])
            if isinstance(payload.get("appAllowlist"), list):
                cleaned = []
                for app_name in payload["appAllowlist"]:
                    val = str(app_name).strip()[:64]
                    if val and val not in cleaned:
                        cleaned.append(val)
                pilot["appAllowlist"] = cleaned
            self._state["flags"]["pilot_enabled"] = pilot["enabled"]
            result = dict(pilot)
        self._broadcast("snapshot", {"pilot": result, "flags": self._state["flags"]})
        return result

    def decide_pilot_plan(
        self, payload: dict[str, Any], *, approve: bool
    ) -> dict[str, Any]:
        plan_id = str(payload.get("plan_id") or "")
        expected_hash = str(payload.get("payload_hash") or "")
        with self._lock:
            pilot = self._state["pilot"]
            if pilot["emergencyStopActive"]:
                raise PermissionError("Emergency Stop is active")
            target = next(
                (p for p in pilot["pendingPlans"] if p["plan_id"] == plan_id), None
            )
            if target is None:
                raise ValueError("Plan not found")
            if approve:
                if expected_hash and expected_hash != target["payload_hash"]:
                    self._append_pilot_audit(
                        "approval_hash_mismatch",
                        "rejected",
                        f"Payload hash mismatch on {plan_id}",
                    )
                    raise PermissionError("Action preview hash mismatch")
                if target["app"] not in pilot["appAllowlist"]:
                    self._append_pilot_audit(
                        "allowlist_block",
                        "refused",
                        f"App {target['app']} is not in the Pilot allowlist",
                    )
                    raise PermissionError("App is not allowlisted")
                if target.get("uses_vision") and not pilot["visionConsentEnabled"]:
                    raise PermissionError("Vision consent is required")
                status = (
                    "completed_dry_run"
                    if pilot["dryRunMode"] or not pilot["companionConnected"]
                    else "approved_dispatched"
                )
                target["status"] = status
                self._append_pilot_audit(
                    "plan_approved",
                    status,
                    f"Plan {plan_id} ({target['preview_id']}) -> {status}",
                )
            else:
                target["status"] = "denied"
                self._append_pilot_audit(
                    "plan_denied",
                    "denied",
                    f"Owner denied plan {plan_id} ({target['preview_id']})",
                )
            result = dict(target)
        self._broadcast("pilot.plan_updated", result)
        return result

    def set_pilot_emergency_stop(self, payload: dict[str, Any]) -> dict[str, Any]:
        active = bool(payload.get("active", True))
        reason = str(payload.get("reason") or "Owner emergency stop")[:200]
        with self._lock:
            pilot = self._state["pilot"]
            pilot["emergencyStopActive"] = active
            if active:
                pilot["enabled"] = False
                self._state["flags"]["pilot_enabled"] = False
                for plan in pilot["pendingPlans"]:
                    if plan["status"] in {"pending_approval", "running"}:
                        plan["status"] = "aborted_emergency_stop"
                self._append_pilot_audit("emergency_stop", "halted", reason)
            else:
                self._append_pilot_audit(
                    "emergency_stop_cleared",
                    "armed_off",
                    "Emergency stop cleared; Pilot stays OFF until explicitly re-enabled.",
                )
            result = dict(pilot)
        self._broadcast(
            "pilot.emergency_stop",
            {"active": active, "reason": reason, "pilot": result},
        )
        return result

    def update_cloud_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        if _contains_forbidden_secret_field(payload):
            raise PermissionError(
                "Plaintext API keys are forbidden; store secrets only in Curie's vault"
            )
        with self._lock:
            cloud = self._state["cloud"]
            if "kill_switch" in payload:
                cloud["kill_switch"] = bool(payload["kill_switch"])
                if cloud["kill_switch"]:
                    cloud["enabled"] = False
            if "enabled" in payload:
                cloud["enabled"] = bool(payload["enabled"]) and not bool(
                    cloud["kill_switch"]
                )
            if isinstance(payload.get("selected_providers"), list):
                allowed = {"nvidia_nim", "openrouter"}
                cloud["selected_providers"] = [
                    p
                    for p in dict.fromkeys(
                        str(x) for x in payload["selected_providers"]
                    )
                    if p in allowed
                ]
            if "rate_limited" in payload:
                cloud["rate_limited"] = bool(payload["rate_limited"])
                if cloud["rate_limited"]:
                    cloud["metrics"]["rateLimitFallbacks"] += 1
                    cloud["activeDisclosure"] = {
                        "route": "local_fallback",
                        "provider": "Curie Local Runtime",
                        "model": "local GGUF",
                        "disclosedAt": _now_iso(),
                        "fallbackReason": "Free cloud provider rate-limited; fell back to local model.",
                    }
            self._state["flags"]["cloud_fast_lane"] = cloud["enabled"]
            result = dict(cloud)
        self._broadcast("cloud.disclosure", result)
        return result

    def forward_to_backend(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """Best-effort proxy hook for GPT's live backend contract when configured."""
        if not self.backend_url:
            return None
        url = f"{self.backend_url}{path}"
        headers = {"Accept": "application/json"}
        token = os.getenv("CURIE_API_AUTH_TOKEN", "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        raw = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            raw = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=raw, headers=headers, method=method)
        try:
            # Scheme and loopback/Tailscale host are validated by _validate_backend_url.
            with urllib.request.urlopen(req, timeout=2.5) as resp:  # nosec B310
                if 200 <= resp.status < 300:
                    return json.loads(resp.read().decode("utf-8"))
        except Exception:
            return None
        return None


def make_handler(
    adapter_state: PresenceAdapterState, shutdown_event: threading.Event
) -> type[BaseHTTPRequestHandler]:
    class _PresenceHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _write_security_headers(self) -> None:
            for key, value in _SECURITY_HEADERS.items():
                self.send_header(key, value)

        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._write_security_headers()
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length < 0 or length > _MAX_REQUEST_BODY_BYTES:
                raise ValueError("Request body exceeds size limit")
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("JSON body must be an object")
            return parsed

        def do_GET(self) -> None:  # noqa: N802
            route = urlsplit(self.path).path
            if route in STATIC_FILES:
                filename, content_type = STATIC_FILES[route]
                file_path = (WEB_PRESENCE_DIR / filename).resolve()
                if (
                    not file_path.is_file()
                    or file_path.parent != WEB_PRESENCE_DIR.resolve()
                ):
                    self._send_json(404, {"detail": "Asset not found"})
                    return
                body = file_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self._write_security_headers()
                self.end_headers()
                self.wfile.write(body)
                return

            if route == "/api/presence/state":
                remote = adapter_state.forward_to_backend("GET", route)
                self._send_json(200, remote or adapter_state.snapshot())
                return

            if route == "/api/presence/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                sub = adapter_state.subscribe()
                try:
                    initial = json.dumps(
                        {"type": "snapshot", "data": adapter_state.snapshot()}
                    )
                    self.wfile.write(f"data: {initial}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    while not shutdown_event.is_set():
                        try:
                            event = sub.get(timeout=1.0)
                            payload = json.dumps(event)
                            self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                            self.wfile.flush()
                        except queue.Empty:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    adapter_state.unsubscribe(sub)
                return

            self._send_json(404, {"detail": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            route = urlsplit(self.path).path
            try:
                body = self._read_json_body()
            except (ValueError, json.JSONDecodeError) as exc:
                self._send_json(400, {"detail": str(exc)})
                return

            if _contains_forbidden_secret_field(body):
                self._send_json(
                    400,
                    {
                        "detail": "Plaintext API keys are forbidden; configure secrets only through Curie's vault."
                    },
                )
                return

            try:
                if route == "/api/presence/state/transition":
                    self._send_json(200, adapter_state.transition_presence(body))
                elif route == "/api/presence/wake/config":
                    self._send_json(200, adapter_state.update_wake_config(body))
                elif route == "/api/presence/wake/enroll":
                    self._send_json(200, adapter_state.record_wake_enrollment(body))
                elif route == "/api/presence/wake/reset":
                    self._send_json(200, adapter_state.reset_wake_voiceprint())
                elif route == "/api/presence/wake/verify":
                    self._send_json(200, adapter_state.verify_wake_speaker(body))
                elif route == "/api/presence/pilot/config":
                    self._send_json(200, adapter_state.update_pilot_config(body))
                elif route == "/api/presence/pilot/approve":
                    self._send_json(
                        200, adapter_state.decide_pilot_plan(body, approve=True)
                    )
                elif route == "/api/presence/pilot/deny":
                    self._send_json(
                        200, adapter_state.decide_pilot_plan(body, approve=False)
                    )
                elif route == "/api/presence/pilot/emergency-stop":
                    self._send_json(200, adapter_state.set_pilot_emergency_stop(body))
                elif route == "/api/presence/pilot/check-input":
                    verdict = check_pilot_sensitive_input(
                        text=str(body.get("text") or ""),
                        target_role=str(body.get("targetRole") or ""),
                        target_label=str(body.get("targetLabel") or ""),
                    )
                    self._send_json(200, verdict)
                elif route == "/api/presence/cloud/config":
                    self._send_json(200, adapter_state.update_cloud_config(body))
                elif route == "/api/presence/cloud/kill-switch":
                    self._send_json(
                        200,
                        adapter_state.update_cloud_config(
                            {"kill_switch": bool(body.get("active", True))}
                        ),
                    )
                elif route == "/api/presence/cloud/route-preview":
                    self._send_json(200, {"status": "recorded"})
                else:
                    self._send_json(404, {"detail": "Unknown presence endpoint"})
            except PermissionError as exc:
                self._send_json(403, {"detail": str(exc)})
            except ValueError as exc:
                self._send_json(400, {"detail": str(exc)})

    return _PresenceHandler


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def create_presence_server(
    *,
    port: int = 0,
    backend_url: str | None = None,
    state_dir: Path | None = None,
    reduced_motion: bool = False,
) -> tuple[ThreadingHTTPServer, PresenceAdapterState, threading.Event]:
    """Create a loopback-only Presence HUD HTTP server (useful for CLI & tests)."""
    actual_port = port if port > 0 else _find_free_port()
    shutdown_event = threading.Event()
    adapter_state = PresenceAdapterState(
        state_dir=state_dir,
        backend_url=backend_url,
        reduced_motion=reduced_motion,
    )
    handler = make_handler(adapter_state, shutdown_event)
    server = ThreadingHTTPServer(("127.0.0.1", actual_port), handler)
    return server, adapter_state, shutdown_event


def show_presence(
    *,
    port: int = 0,
    backend_url: str | None = None,
    open_browser: bool = True,
    reduced_motion: bool = False,
) -> None:
    """Start the local Curie Presence HUD HTTP+SSE server until Ctrl-C."""
    server, adapter_state, shutdown_event = create_presence_server(
        port=port,
        backend_url=backend_url,
        reduced_motion=reduced_motion,
    )
    bound_port = server.server_address[1]
    url = f"http://127.0.0.1:{bound_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    print(
        f"Curie Presence HUD ({adapter_state.adapter_mode} adapter) listening at {url}\n"
        "Feature flags default OFF: wake_listening=false, pilot_enabled=false, cloud_fast_lane=false.\n"
        "Press Ctrl-C to stop."
    )
    if open_browser:
        webbrowser.open(url)

    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        shutdown_event.set()
        server.shutdown()
        server.server_close()


if __name__ == "__main__":  # pragma: no cover
    show_presence(open_browser=False)
