"""End-to-end tests for the compiled Rust `curie-presence` binary, CLI launcher, and safety invariants."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import urllib.error
import urllib.request

import pytest

from cli import presence_hud

REPO_ROOT = Path(__file__).resolve().parent.parent
PRESENCE_ROOT = REPO_ROOT / "presence"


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
def rust_presence_server(tmp_path):
    binary = presence_hud.resolve_presence_binary(build_if_missing=True)
    state_dir = tmp_path / "presence-state"
    cmd = presence_hud.build_presence_command(
        binary=binary,
        port=0,
        state_dir=state_dir,
        print_addr=True,
    )
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        first_line = proc.stdout.readline().strip()
        assert first_line.startswith(
            "LISTENING http://127.0.0.1:"
        ), f"Unexpected startup output: {first_line!r}"
        base_url = first_line.removeprefix("LISTENING ").strip()
        yield base_url, state_dir
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)


def test_rust_presence_default_flags_off_and_hardened_headers(rust_presence_server):
    base_url, _ = rust_presence_server
    with urllib.request.urlopen(f"{base_url}/", timeout=3) as resp:
        assert resp.status == 200
        html = resp.read().decode("utf-8")
        assert "Curie Presence" in html
        assert "default-src 'self'" in resp.headers.get("Content-Security-Policy", "")
        assert resp.headers.get("X-Content-Type-Options") == "nosniff"
        assert resp.headers.get("X-Frame-Options") == "DENY"

    status, _, state = _http_json(f"{base_url}/api/presence/state")
    assert status == 200
    assert state["runtime"] == "rust-curie-presence"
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


def test_rust_presence_blocks_path_traversal(rust_presence_server):
    base_url, _ = rust_presence_server
    for bad_path in ("/../cli/main.py", "/%2e%2e/main.py", "/secrets.env"):
        status, _, _ = _http_json(f"{base_url}{bad_path}")
        assert status == 404


def test_rust_presence_wake_enrollment_0600_voiceprint_and_media_rejection(
    rust_presence_server,
):
    base_url, state_dir = rust_presence_server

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


def test_rust_presence_pilot_sensitive_refusal_approval_gate_and_estop(
    rust_presence_server,
):
    base_url, _ = rust_presence_server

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
            "payload_hash": "sha256:demo-plan-0001",
        },
    )
    assert status == 200
    assert approved["status"] == "completed_dry_run"

    # Emergency stop engages
    status, _, stopped = _http_json(
        f"{base_url}/api/presence/pilot/emergency-stop",
        method="POST",
        payload={"active": True, "reason": "Test stop"},
    )
    assert status == 200
    assert stopped["emergencyStopActive"] is True
    assert stopped["enabled"] is False


def test_rust_presence_cloud_rejects_plaintext_keys_and_enforces_kill_switch(
    rust_presence_server,
):
    base_url, _ = rust_presence_server

    forbidden_field = "nvidia_" + "api_key"
    status, _, err = _http_json(
        f"{base_url}/api/presence/cloud/config",
        method="POST",
        payload={"enabled": True, forbidden_field: "rejected-in-test"},
    )
    assert status == 400
    assert "vault" in err["detail"].lower()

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
    assert args.companion_url is None
    assert args.mock is False
    assert args.no_open is False
    assert args.reduced_motion is False


def test_rust_presence_companion_v1_bff_proxy_auth_csrf_and_sse(tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    received: list[tuple[str, str, dict[str, str], str]] = []

    class _MockCompanionV1(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):  # noqa: N802
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            received.append(("GET", self.path, hdrs, ""))
            if self.path == "/companion/v1/status":
                body = json.dumps(
                    {
                        "presence": {
                            "state": "tool-running",
                            "transcript": "Running check",
                            "seq": 4,
                        },
                        "wake": {
                            "enabled": False,
                            "phrase": "Curie",
                            "enrolled": True,
                            "samples": 3,
                        },
                        "pilot": {
                            "enabled": False,
                            "stopped": False,
                            "apps": ["Notes"],
                        },
                        "cloud": {
                            "enabled": False,
                            "providers": ["nvidia"],
                        },
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/companion/v1/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(
                    b'event: presence\ndata: {"state":"listening","transcript":"Hey Curie","seq":5}\n\n'
                )
                self.wfile.flush()
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length).decode("utf-8")
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            received.append(("POST", self.path, hdrs, raw))
            body = json.dumps(
                {"id": "plan-1", "status": "authorized", "authorized_by": "owner"}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockCompanionV1)
    mock_port = mock_srv.server_address[1]
    t = threading.Thread(target=mock_srv.serve_forever, daemon=True)
    t.start()

    voice_tok = "voice-bff-test-tok"
    owner_tok = "owner-bff-test-tok"
    binary = presence_hud.resolve_presence_binary(build_if_missing=True)
    cmd = presence_hud.build_presence_command(
        binary=binary,
        port=0,
        companion_url=f"http://127.0.0.1:{mock_port}/companion/v1",
        state_dir=tmp_path / "bff-state",
        print_addr=True,
    )
    env = dict(os.environ)
    env["CURIE_VOICE_API_TOKEN"] = voice_tok
    env["CURIE_COMPANION_OWNER_TOKEN"] = owner_tok
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env
    )
    try:
        assert proc.stdout is not None
        first_line = proc.stdout.readline().strip()
        base_url = first_line.removeprefix("LISTENING ").strip()

        # 1) CSRF endpoint advertises Companion v1 BFF without leaking tokens
        st_csrf, _, csrf_body = _http_json(f"{base_url}/api/presence/csrf")
        assert st_csrf == 200
        assert csrf_body["companion_v1_configured"] is True
        csrf_tok = csrf_body["csrf_token"]
        assert voice_tok not in json.dumps(csrf_body)
        assert owner_tok not in json.dumps(csrf_body)

        # 2) Non-owner GET /companion/v1/status injects Bearer voice token ONLY
        st_stat, _, stat_body = _http_json(f"{base_url}/companion/v1/status")
        assert st_stat == 200
        assert stat_body["presence"]["state"] == "tool-running"
        status_req = [r for r in received if r[1] == "/companion/v1/status"][-1]
        assert status_req[2].get("authorization") == f"Bearer {voice_tok}"
        assert "x-curie-owner-token" not in status_req[2]

        # 3) Browser POST without CSRF header is rejected with 403
        st_no_csrf, _, _ = _http_json(
            f"{base_url}/companion/v1/pilot/decide",
            method="POST",
            payload={"id": "plan-1", "approve": True},
        )
        assert st_no_csrf == 403

        # 4) Browser POST with valid CSRF injects Bearer AND X-Curie-Owner-Token
        req = urllib.request.Request(
            f"{base_url}/companion/v1/pilot/decide",
            data=json.dumps({"id": "plan-1", "approve": True}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-Curie-CSRF": csrf_tok,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            assert resp.status == 200
            decided = json.loads(resp.read().decode("utf-8"))
        assert decided["status"] == "authorized"
        decide_req = [r for r in received if r[1] == "/companion/v1/pilot/decide"][-1]
        assert decide_req[2].get("authorization") == f"Bearer {voice_tok}"
        assert decide_req[2].get("x-curie-owner-token") == owner_tok

        # 5) Named SSE stream proxies `event: presence` with Bearer auth
        with urllib.request.urlopen(
            f"{base_url}/companion/v1/events", timeout=3
        ) as resp:
            assert resp.status == 200
            assert "text/event-stream" in resp.headers.get("Content-Type", "")
            sse_text = resp.read().decode("utf-8")
        assert "event: presence" in sse_text
        assert '"seq":5' in sse_text
    finally:
        proc.terminate()
        proc.wait(timeout=3)
        mock_srv.shutdown()
        mock_srv.server_close()


def test_no_swift_files_remain_and_rust_presence_crate_exists():
    assert not (REPO_ROOT / "macos" / "CurieCompanion").exists()
    assert not list(PRESENCE_ROOT.rglob("*.swift"))
    assert (PRESENCE_ROOT / "Cargo.toml").is_file()
    assert (PRESENCE_ROOT / "src" / "main.rs").is_file()
    assert (PRESENCE_ROOT / "src" / "http.rs").is_file()
    assert (PRESENCE_ROOT / "src" / "guards.rs").is_file()
    assert (PRESENCE_ROOT / "src" / "macos.rs").is_file()
    assert (PRESENCE_ROOT / "src" / "voice_dsp.rs").is_file()
    assert (REPO_ROOT / "docs" / "RUST_CORE_MIGRATION_ROADMAP.md").is_file()


def test_rust_presence_phase5b_local_pcm16_voiceprint_dsp(rust_presence_server):
    import base64
    import math
    import struct

    base_url, state_dir = rust_presence_server

    def _synth_b64(f0: float, formants: tuple[float, ...], n: int = 2400) -> str:
        sr = 16000.0
        pcm = bytearray()
        for i in range(n):
            t = i / sr
            v = 0.50 * math.sin(2.0 * math.pi * f0 * t)
            for idx, freq in enumerate(formants):
                v += (0.30 / (idx + 1)) * math.sin(2.0 * math.pi * freq * t)
            sample = int(max(-0.95, min(0.95, v)) * 20000.0)
            pcm.extend(struct.pack("<h", sample))
        return base64.b64encode(bytes(pcm)).decode("ascii")

    # Enroll 3 local owner PCM16 samples
    for idx, f0 in enumerate((124.0, 127.0, 123.0), start=1):
        status, _, wake = _http_json(
            f"{base_url}/api/presence/wake/enroll",
            method="POST",
            payload={
                "phrase": f"Curie local dsp {idx}",
                "pcm16_b64": _synth_b64(f0, (395.0, 1080.0, 2000.0)),
                "sampleRateHz": 16000,
            },
        )
        assert status == 200
    assert wake["voiceIdEnrolled"] is True
    vp_data = json.loads((state_dir / "voiceprints" / "owner.vp.json").read_text())
    assert len(vp_data["embedding_centroid"]) == 16

    # Verify matching owner PCM16 probe
    st_ok, _, res_ok = _http_json(
        f"{base_url}/api/presence/wake/verify",
        method="POST",
        payload={
            "pcm16_b64": _synth_b64(126.0, (398.0, 1085.0, 2005.0)),
            "sampleRateHz": 16000,
        },
    )
    assert st_ok == 200
    assert res_ok["accepted"] is True
    assert res_ok["reason"] == "owner_verified"
    assert res_ok["cloudAudioSent"] is False

    # Reject distinct speaker PCM16 probe
    st_no, _, res_no = _http_json(
        f"{base_url}/api/presence/wake/verify",
        method="POST",
        payload={
            "pcm16_b64": _synth_b64(275.0, (780.0, 2700.0, 4800.0)),
            "sampleRateHz": 16000,
        },
    )
    assert st_no == 200
    assert res_no["accepted"] is False
    assert res_no["reason"] == "non_owner_voice_rejected"
    assert res_no["cloudAudioSent"] is False
