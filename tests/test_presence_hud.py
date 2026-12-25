"""Tests for Curie Presence HUD server, CLI command, safety invariants, and macOS companion structure."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import threading
import urllib.error
import urllib.request

import pytest

from cli import presence_hud

REPO_ROOT = Path(__file__).resolve().parent.parent
MACOS_ROOT = REPO_ROOT / "macos" / "CurieCompanion"


def _http_json(
    url: str, method: str = "GET", payload: dict | None = None
) -> tuple[int, dict, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            return (
                resp.status,
                dict(resp.headers.items()),
                json.loads(resp.read().decode("utf-8")),
            )
    except urllib.error.HTTPError as exc:
        return (
            exc.code,
            dict(exc.headers.items()),
            json.loads(exc.read().decode("utf-8")),
        )


@pytest.fixture()
def presence_server(tmp_path):
    server, state, shutdown_event = presence_hud.create_presence_server(
        port=0,
        state_dir=tmp_path / "presence-state",
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}", state, tmp_path / "presence-state"
    shutdown_event.set()
    server.shutdown()
    server.server_close()


def test_default_flags_are_off_and_headers_are_hardened(presence_server):
    base_url, _, _ = presence_server
    with urllib.request.urlopen(f"{base_url}/", timeout=3) as resp:
        assert resp.status == 200
        html = resp.read().decode("utf-8")
        assert "Curie Presence" in html
        assert "default-src 'self'" in resp.headers.get("Content-Security-Policy", "")
        assert resp.headers.get("X-Content-Type-Options") == "nosniff"
        assert resp.headers.get("X-Frame-Options") == "DENY"

    status, _, state = _http_json(f"{base_url}/api/presence/state")
    assert status == 200
    assert state["adapterMode"] == "mock"
    assert state["flags"] == {
        "wake_listening": False,
        "pilot_enabled": False,
        "cloud_fast_lane": False,
    }
    assert state["pilot"]["dryRunMode"] is True
    assert state["pilot"]["visionConsentEnabled"] is False
    assert state["pilot"]["ubuntuDirectControl"] is False
    assert state["cloud"]["vaultStatus"]["plaintextFilesForbidden"] is True


def test_path_traversal_and_unknown_assets_return_404(presence_server):
    base_url, _, _ = presence_server
    for bad_path in ("/../cli/main.py", "/%2e%2e/main.py", "/secrets.env"):
        status, _, _ = _http_json(f"{base_url}{bad_path}")
        assert status == 404


def test_wake_enrollment_persists_owner_only_0600_voiceprint_and_rejects_media(
    presence_server,
):
    base_url, _, state_dir = presence_server

    # Cannot enable wake before enrollment
    status, _, body = _http_json(
        f"{base_url}/api/presence/wake/config",
        method="POST",
        payload={"enabled": True},
    )
    assert status == 400
    assert "enrollment" in body["detail"].lower()

    # Enroll 3 phrases locally
    for idx in range(1, 4):
        status, _, wake = _http_json(
            f"{base_url}/api/presence/wake/enroll",
            method="POST",
            payload={"phrase": f"Curie test phrase {idx}"},
        )
        assert status == 200
    assert wake["voiceIdEnrolled"] is True

    vp_file = state_dir / "voiceprints" / "owner.vp.json"
    assert vp_file.is_file()
    mode = stat.S_IMODE(os.stat(vp_file).st_mode)
    assert mode == 0o600

    # Reject TV/media playback and accept owner voice without cloud audio
    status, _, media = _http_json(
        f"{base_url}/api/presence/wake/verify",
        method="POST",
        payload={"speakerType": "media", "score": 0.25},
    )
    assert status == 200
    assert media["accepted"] is False
    assert media["reason"] == "media_playback_rejected"
    assert media["cloudAudioSent"] is False

    status, _, owner = _http_json(
        f"{base_url}/api/presence/wake/verify",
        method="POST",
        payload={"speakerType": "owner", "score": 0.91},
    )
    assert status == 200
    assert owner["accepted"] is True
    assert owner["cloudAudioSent"] is False

    # Reset deletes local voiceprint
    status, _, reset_wake = _http_json(
        f"{base_url}/api/presence/wake/reset",
        method="POST",
        payload={},
    )
    assert status == 200
    assert reset_wake["voiceIdEnrolled"] is False
    assert not vp_file.exists()


def test_pilot_sensitive_input_refusal_approval_gate_and_emergency_stop(
    presence_server,
):
    base_url, _, _ = presence_server

    # Refuse AXSecureTextField, passwords, and payment cards
    for bad in (
        {"text": "abc", "targetRole": "AXSecureTextField"},
        {"text": "4111-1111-1111-1111", "targetRole": "AXTextField"},
        {"text": "my password is secret", "targetRole": "AXTextField"},
    ):
        status, _, verdict = _http_json(
            f"{base_url}/api/presence/pilot/check-input",
            method="POST",
            payload=bad,
        )
        assert status == 200
        assert verdict["refused"] is True

    # Tampered hash rejected
    status, _, _ = _http_json(
        f"{base_url}/api/presence/pilot/approve",
        method="POST",
        payload={"plan_id": "pilot-demo-01", "payload_hash": "sha256:wrong"},
    )
    assert status == 403

    # Valid hash completes dry-run
    status, _, approved = _http_json(
        f"{base_url}/api/presence/pilot/approve",
        method="POST",
        payload={
            "plan_id": "pilot-demo-01",
            "payload_hash": "sha256:9f4b2c7d8e1a6b3f",
        },
    )
    assert status == 200
    assert approved["status"] == "completed_dry_run"

    # Emergency stop engages and blocks further approvals
    status, _, stopped = _http_json(
        f"{base_url}/api/presence/pilot/emergency-stop",
        method="POST",
        payload={"active": True, "reason": "Test stop"},
    )
    assert status == 200
    assert stopped["emergencyStopActive"] is True
    assert stopped["enabled"] is False


def test_cloud_fast_lane_rejects_plaintext_api_keys_and_enforces_kill_switch(
    presence_server,
):
    base_url, _, _ = presence_server

    # Plaintext key submission must be rejected with HTTP 400
    forbidden_field = "nvidia_" + "api_key"
    status, _, err = _http_json(
        f"{base_url}/api/presence/cloud/config",
        method="POST",
        payload={"enabled": True, forbidden_field: "rejected-in-test"},
    )
    assert status == 400
    assert "vault" in err["detail"].lower()

    # Valid opt-in only permits NVIDIA Nemotron and OpenRouter free
    status, _, cloud = _http_json(
        f"{base_url}/api/presence/cloud/config",
        method="POST",
        payload={
            "enabled": True,
            "selected_providers": ["nvidia_nim", "openrouter", "openai_paid"],
        },
    )
    assert status == 200
    assert cloud["enabled"] is True
    assert cloud["selected_providers"] == ["nvidia_nim", "openrouter"]

    # Kill switch immediately disables
    status, _, killed = _http_json(
        f"{base_url}/api/presence/cloud/kill-switch",
        method="POST",
        payload={"active": True},
    )
    assert status == 200
    assert killed["kill_switch"] is True
    assert killed["enabled"] is False


def test_backend_url_validation_allows_only_loopback_or_https_tailscale():
    assert (
        presence_hud._validate_backend_url("http://127.0.0.1:8000")
        == "http://127.0.0.1:8000"
    )
    assert (
        presence_hud._validate_backend_url("https://yi-server.tail123.ts.net")
        == "https://yi-server.tail123.ts.net"
    )
    with pytest.raises(ValueError):
        presence_hud._validate_backend_url("https://public.example.com")
    with pytest.raises(ValueError):
        presence_hud._validate_backend_url("http://yi-server.tail123.ts.net")


def test_cli_presence_parser_defaults():
    from cli.main import _build_parser

    args = _build_parser().parse_args(["presence"])
    assert args.command == "presence"
    assert args.port == 0
    assert args.backend_url is None
    assert args.mock is False
    assert args.no_open is False
    assert args.reduced_motion is False


def test_macos_companion_swift_package_structure_and_invariants():
    expected_files = [
        MACOS_ROOT / "Package.swift",
        MACOS_ROOT / "Sources" / "CurieCompanionCore" / "PresenceContract.swift",
        MACOS_ROOT / "Sources" / "CurieCompanionCore" / "SafetyGuards.swift",
        MACOS_ROOT / "Sources" / "CurieCompanionCore" / "KeychainStore.swift",
        MACOS_ROOT / "Sources" / "CurieCompanionCore" / "CurieChannelClient.swift",
        MACOS_ROOT / "Sources" / "CurieCompanionCore" / "WakeVoiceEngine.swift",
        MACOS_ROOT
        / "Sources"
        / "CurieCompanionCore"
        / "PilotAccessibilityEngine.swift",
        MACOS_ROOT / "Sources" / "CurieCompanion" / "CurieCompanionApp.swift",
        MACOS_ROOT / "Tests" / "CurieCompanionTests" / "CurieCompanionCoreTests.swift",
    ]
    for path in expected_files:
        assert path.is_file(), f"Missing macOS companion file: {path}"

    contract_src = (
        MACOS_ROOT / "Sources" / "CurieCompanionCore" / "PresenceContract.swift"
    ).read_text(encoding="utf-8")
    assert "wakeListening: Bool = false" in contract_src
    assert "pilotEnabled: Bool = false" in contract_src
    assert "cloudFastLane: Bool = false" in contract_src

    guards_src = (
        MACOS_ROOT / "Sources" / "CurieCompanionCore" / "SafetyGuards.swift"
    ).read_text(encoding="utf-8")
    assert "axsecuretextfield" in guards_src
    assert "isLikelyPaymentCard" in guards_src

    app_src = (
        MACOS_ROOT / "Sources" / "CurieCompanion" / "CurieCompanionApp.swift"
    ).read_text(encoding="utf-8")
    assert "accessibilityReduceMotion" in app_src
    assert "MenuBarExtra" in app_src
    assert "NSPanel" in app_src
