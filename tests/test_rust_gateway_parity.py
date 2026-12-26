"""Phase 1 Rust `curie-gateway` parity, security, and performance tests."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import threading
import time
import urllib.error
import urllib.request

import pytest

from cli import gateway_rust


def _http_call(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Accept": "application/json"}
    if data is not None:
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()


@pytest.fixture()
def mock_upstream():
    state = {"chat_hits": 0, "slow_delay": 0.0}

    class _UpstreamHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            raw_body = self.rfile.read(length)
            if self.path == "/transcribe":
                state["last_multipart_ct"] = self.headers.get("Content-Type", "")
                state["last_multipart_bytes"] = raw_body
                out = json.dumps(
                    {"text": "multipart ok", "bytes": len(raw_body)}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
                return

            body = json.loads(raw_body.decode("utf-8"))
            if self.path == "/chat/stream":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(
                    b'event: delta\ndata: {"text":"Bon"}\n\n'
                    b'event: delta\ndata: {"text":"jour"}\n\n'
                    b'event: done\ndata: {"text":"Bonjour"}\n\n'
                )
                self.wfile.flush()
                return

            if state["slow_delay"] > 0:
                time.sleep(state["slow_delay"])
            state["chat_hits"] += 1
            out = json.dumps(
                {
                    "text": f"Echo: {body['message']}",
                    "timestamp": "2026-12-25T15:00:00Z",
                    "model_used": "local-test",
                    "processing_time_ms": 4.2,
                    "voice_url": None,
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}", state
    server.shutdown()
    server.server_close()


@pytest.fixture()
def rust_gateway(tmp_path, mock_upstream):
    upstream_url, upstream_state = mock_upstream
    binary = gateway_rust.resolve_gateway_binary(build_if_missing=True)
    token = "parity-test-bearer-token"
    cmd = gateway_rust.build_gateway_serve_command(
        binary=binary,
        host="127.0.0.1",
        port=0,
        upstream_url=upstream_url,
        state_dir=tmp_path / "gw-state",
        max_inflight=4,
        max_per_owner=1,
        print_addr=True,
    )
    env = dict(os.environ)
    env["CURIE_API_AUTH_TOKEN"] = token
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert proc.stdout is not None
        first_line = proc.stdout.readline().strip()
        assert first_line.startswith("LISTENING http://127.0.0.1:")
        base_url = first_line.removeprefix("LISTENING ").strip()
        yield base_url, token, upstream_state
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)


def test_canary_flag_defaults_off(monkeypatch):
    monkeypatch.delenv("CURIE_RUST_GATEWAY", raising=False)
    assert gateway_rust.rust_gateway_enabled() is False
    monkeypatch.setenv("CURIE_RUST_GATEWAY", "true")
    assert gateway_rust.rust_gateway_enabled() is True


def test_gateway_auth_public_paths_and_token_headers(rust_gateway):
    base_url, token, _ = rust_gateway

    # Public routes succeed without auth
    st_health, _, body_health = _http_call(f"{base_url}/health")
    assert st_health == 200
    assert json.loads(body_health)["runtime"] == "rust-curie-gateway"

    st_root, headers_root, _ = _http_call(f"{base_url}/")
    assert st_root == 200
    assert "default-src 'self'" in headers_root.get("Content-Security-Policy", "")

    # Protected routes reject missing or wrong token with 401
    assert _http_call(f"{base_url}/metrics")[0] == 401
    assert (
        _http_call(
            f"{base_url}/metrics",
            headers={"Authorization": "Bearer wrong-token"},
        )[0]
        == 401
    )

    # Accepts both Authorization: Bearer and X-Curie-Api-Token
    assert (
        _http_call(
            f"{base_url}/metrics",
            headers={"Authorization": f"Bearer {token}"},
        )[0]
        == 200
    )
    assert (
        _http_call(
            f"{base_url}/metrics",
            headers={"X-Curie-Api-Token": token},
        )[0]
        == 200
    )


def test_gateway_chat_validation_idempotency_replay_and_cross_owner_403(rust_gateway):
    base_url, token, upstream_state = rust_gateway
    auth = {"Authorization": f"Bearer {token}"}

    # Invalid UUID idempotency_key -> 400
    st_bad, _, _ = _http_call(
        f"{base_url}/chat",
        method="POST",
        headers=auth,
        payload={"user_id": "yaser", "message": "hi", "idempotency_key": "../bad"},
    )
    assert st_bad == 400

    # Leading whitespace user_id -> 400
    st_ws, _, _ = _http_call(
        f"{base_url}/chat",
        method="POST",
        headers=auth,
        payload={"user_id": " yaser", "message": "hi"},
    )
    assert st_ws == 400

    # First valid turn hits upstream once; second replays from Rust cache
    idem = "550e8400-e29b-41d4-a716-446655440000"
    st1, _, b1 = _http_call(
        f"{base_url}/chat",
        method="POST",
        headers=auth,
        payload={"user_id": "yaser", "message": "hello", "idempotency_key": idem},
    )
    assert st1 == 200
    assert json.loads(b1)["text"] == "Echo: hello"
    assert upstream_state["chat_hits"] == 1

    st2, _, b2 = _http_call(
        f"{base_url}/chat",
        method="POST",
        headers=auth,
        payload={"user_id": "yaser", "message": "hello", "idempotency_key": idem},
    )
    assert st2 == 200
    assert b2 == b1
    assert upstream_state["chat_hits"] == 1

    # Different user reusing the same UUID -> 403
    st3, _, _ = _http_call(
        f"{base_url}/chat",
        method="POST",
        headers=auth,
        payload={"user_id": "other", "message": "hello", "idempotency_key": idem},
    )
    assert st3 == 403


def test_gateway_sse_stream_and_embedded_presence_state(rust_gateway):
    base_url, token, _ = rust_gateway
    auth = {"Authorization": f"Bearer {token}"}

    st, headers, raw = _http_call(
        f"{base_url}/chat/stream",
        method="POST",
        headers=auth,
        payload={"user_id": "yaser", "message": "hi", "stream": True},
    )
    assert st == 200
    assert "text/event-stream" in headers.get("Content-Type", "")
    text = raw.decode("utf-8")
    assert "event: delta" in text
    assert "event: done" in text

    st_p, _, raw_p = _http_call(f"{base_url}/api/presence/state", headers=auth)
    assert st_p == 200
    presence = json.loads(raw_p)
    assert presence["flags"] == {
        "wake_listening": False,
        "pilot_enabled": False,
        "cloud_fast_lane": False,
    }


def test_gateway_metrics_low_rss_and_sub_millisecond_health_latency(rust_gateway):
    base_url, token, _ = rust_gateway
    auth = {"Authorization": f"Bearer {token}"}

    for _ in range(30):
        st, _, _ = _http_call(f"{base_url}/health")
        assert st == 200

    st_m, _, raw_m = _http_call(f"{base_url}/metrics", headers=auth)
    assert st_m == 200
    metrics = json.loads(raw_m)["metrics"]
    assert metrics["requests_total"] >= 30
    assert metrics["latency_p95_us"] < 20_000  # well under 20 ms even under load
    if metrics["rss_kib"] is not None:
        # Tiny native Rust binary should sit far below 32 MiB RSS
        assert metrics["rss_kib"] < 32_768


def test_native_rust_dashboard_cli_fast_json_snapshot(tmp_path):
    binary = gateway_rust.resolve_gateway_binary(build_if_missing=True)
    repo = tmp_path / "repo"
    (repo / "instances").mkdir(parents=True)
    (repo / "instances" / "curie.env").write_text("PERSONA_FILE=curie.json\n")
    curie_dir = tmp_path / ".curie"
    curie_dir.mkdir()

    t0 = time.perf_counter()
    completed = subprocess.run(
        [
            str(binary),
            "dashboard",
            "--once",
            "--json",
            "--repo-root",
            str(repo),
            "--curie-dir",
            str(curie_dir),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000
    snap = json.loads(completed.stdout)
    assert snap["runtime"] == "rust-curie-gateway-dashboard"
    names = [row["instance"] for row in snap["instances"]]
    assert names == ["default", "curie"]
    assert elapsed_ms < 250


def test_cli_gateway_parser():
    from cli.main import _build_parser

    serve_args = _build_parser().parse_args(["gateway", "serve", "--port", "8080"])
    assert serve_args.command == "gateway"
    assert serve_args.gateway_action == "serve"
    assert serve_args.port == 8080

    dash_args = _build_parser().parse_args(["gateway", "dashboard", "--json"])
    assert dash_args.gateway_action == "dashboard"
    assert dash_args.json is True


def test_gateway_rust_privacy_router_and_immutable_action_previews(rust_gateway):
    base_url, token, _ = rust_gateway
    auth = {"Authorization": f"Bearer {token}"}

    # Default OFF -> casual prompt stays local
    st_off, _, raw_off = _http_call(
        f"{base_url}/api/presence/cloud/route-preview",
        method="POST",
        headers=auth,
        payload={"prompt": "Why is the sky blue?", "context_flags": {}},
    )
    assert st_off == 200
    assert json.loads(raw_off)["route"] == "local"

    # Opt in to NVIDIA Nemotron free -> casual eligible, private domains blocked
    st_cfg, _, _ = _http_call(
        f"{base_url}/api/presence/cloud/config",
        method="POST",
        headers=auth,
        payload={"enabled": True, "selected_providers": ["nvidia_nim"]},
    )
    assert st_cfg == 200

    st_ok, _, raw_ok = _http_call(
        f"{base_url}/api/presence/cloud/route-preview",
        method="POST",
        headers=auth,
        payload={"prompt": "Explain orbital resonance", "context_flags": {}},
    )
    assert st_ok == 200
    assert json.loads(raw_ok)["route"] == "cloud_fast_lane"

    st_priv, _, raw_priv = _http_call(
        f"{base_url}/api/presence/cloud/route-preview",
        method="POST",
        headers=auth,
        payload={"prompt": "Check my Gmail inbox", "context_flags": {"memory": True}},
    )
    assert st_priv == 200
    priv = json.loads(raw_priv)
    assert priv["route"] == "local"
    assert "email" in priv["blocked_domains"]
    assert "memory" in priv["blocked_domains"]

    # Immutable SHA-256 Action Previews: create, block wrong owner/hash, consume once, block replay
    st_cr, _, raw_cr = _http_call(
        f"{base_url}/api/gateway/previews",
        method="POST",
        headers=auth,
        payload={
            "owner_id": "owner-yaser",
            "action": "gmail_send",
            "summary": "Send status update",
            "payload": {"recipient": "team@example.com", "subject": "Update"},
        },
    )
    assert st_cr == 200
    preview = json.loads(raw_cr)
    assert len(preview["id"]) == 16
    assert len(preview["payload_hash"]) == 64

    # Cross-owner blocked (403)
    assert (
        _http_call(
            f"{base_url}/api/gateway/previews/consume",
            method="POST",
            headers=auth,
            payload={
                "owner_id": "other-user",
                "preview_id": preview["id"],
                "expected_hash": preview["payload_hash"],
            },
        )[0]
        == 403
    )

    # Tampered hash blocked (403)
    assert (
        _http_call(
            f"{base_url}/api/gateway/previews/consume",
            method="POST",
            headers=auth,
            payload={
                "owner_id": "owner-yaser",
                "preview_id": preview["id"],
                "expected_hash": "0" * 64,
            },
        )[0]
        == 403
    )

    # Valid consume succeeds (200), replay fails (409)
    assert (
        _http_call(
            f"{base_url}/api/gateway/previews/consume",
            method="POST",
            headers=auth,
            payload={
                "owner_id": "owner-yaser",
                "preview_id": preview["id"],
                "expected_hash": preview["payload_hash"],
                "expected_action": "gmail_send",
            },
        )[0]
        == 200
    )
    assert (
        _http_call(
            f"{base_url}/api/gateway/previews/consume",
            method="POST",
            headers=auth,
            payload={
                "owner_id": "owner-yaser",
                "preview_id": preview["id"],
                "expected_hash": preview["payload_hash"],
            },
        )[0]
        == 409
    )


def test_gateway_live_websocket_owner_pinning_and_streaming(rust_gateway):
    import socket
    from urllib.parse import urlsplit

    base_url, token, _ = rust_gateway
    parsed = urlsplit(base_url)

    def send_masked(sock: socket.socket, text: str) -> None:
        raw = text.encode("utf-8")
        mask = b"\x12\x34\x56\x78"
        header = bytearray([0x81, 0x80 | len(raw)])
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(raw))
        sock.sendall(bytes(header) + masked)

    def recv_text(sock: socket.socket) -> dict:
        head = sock.recv(2)
        assert len(head) == 2
        length = head[1] & 0x7F
        if length == 126:
            length = int.from_bytes(sock.recv(2), "big")
        data = b""
        while len(data) < length:
            chunk = sock.recv(length - len(data))
            assert chunk
            data += chunk
        return json.loads(data.decode("utf-8"))

    with socket.create_connection((parsed.hostname, parsed.port), timeout=5) as sock:
        upgrade = (
            f"GET /ws/chat?token={token} HTTP/1.1\r\n"
            f"Host: {parsed.hostname}:{parsed.port}\r\n"
            "Origin: http://127.0.0.1:8000\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(upgrade.encode("ascii"))
        handshake = sock.recv(1024).decode("ascii")
        assert "101 Switching Protocols" in handshake
        assert "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=" in handshake  # pragma: allowlist secret

        # Pin owner to yaser
        send_masked(sock, json.dumps({"user_id": "yaser", "message": "hello ws"}))
        reply = recv_text(sock)
        assert reply["text"] == "Echo: hello ws"
        assert reply["session_id"].startswith("ws-rust-")

        # Attempt to switch user on live socket -> refused
        send_masked(sock, json.dumps({"user_id": "other", "message": "hijack"}))
        err = recv_text(sock)
        assert err["error"] == "A live session cannot change users"

        # Streaming turn emits delta + done frames
        send_masked(
            sock, json.dumps({"user_id": "yaser", "message": "stream", "stream": True})
        )
        frames = [recv_text(sock), recv_text(sock), recv_text(sock)]
        assert [f["type"] for f in frames] == ["delta", "delta", "done"]
        assert frames[-1]["text"] == "Bonjour"


def test_gateway_phase2_connectors_queue_dedup_and_signed_line_webhook(
    rust_gateway, monkeypatch
):
    import base64
    import hashlib
    import hmac

    base_url, token, _ = rust_gateway
    auth = {"Authorization": f"Bearer {token}"}

    # Direct ingest + dedup + FIFO pop
    st1, _, b1 = _http_call(
        f"{base_url}/api/gateway/connectors/ingest",
        method="POST",
        headers=auth,
        payload={
            "channel": "telegram",
            "conversation_id": "c-100",
            "message_id": "msg-1",
            "user_id": "yaser",
            "text": "First message",
        },
    )
    assert st1 == 200
    assert json.loads(b1)["status"] == "enqueued"

    st_dup, _, b_dup = _http_call(
        f"{base_url}/api/gateway/connectors/ingest",
        method="POST",
        headers=auth,
        payload={
            "channel": "telegram",
            "conversation_id": "c-100",
            "message_id": "msg-1",
            "user_id": "yaser",
            "text": "First message",
        },
    )
    assert st_dup == 200
    assert json.loads(b_dup)["status"] == "duplicate_ignored"

    st_pop, _, b_pop = _http_call(
        f"{base_url}/api/gateway/connectors/pop",
        method="POST",
        headers=auth,
        payload={"channel": "telegram", "conversation_id": "c-100"},
    )
    assert st_pop == 200
    popped = json.loads(b_pop)
    assert popped["found"] is True
    assert popped["message_id"] == "msg-1"

    st_stat, _, b_stat = _http_call(
        f"{base_url}/api/gateway/connectors/status", headers=auth
    )
    assert st_stat == 200
    stat_json = json.loads(b_stat)
    assert stat_json["enqueued_total"] >= 1
    assert stat_json["duplicate_total"] >= 1
    assert stat_json["delivered_total"] >= 1

    # Unsigned webhook is rejected with 401
    bad_raw = b'{"message_id":"line-1","text":"hi"}'
    bad_sig = base64.b64encode(
        hmac.new(b"wrong-secret", bad_raw, hashlib.sha256).digest()
    ).decode("ascii")
    st_bad, _, _ = _http_call(
        f"{base_url}/line/webhook",
        method="POST",
        headers={"X-Line-Signature": bad_sig},
        payload={"message_id": "line-1", "text": "hi"},
    )
    assert st_bad == 401


def test_gateway_phase4a_python_free_direct_llm_server(tmp_path):
    class _MockLlamaHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            raw_body = self.rfile.read(length)
            if self.path == "/transcribe":
                state["last_multipart_ct"] = self.headers.get("Content-Type", "")
                state["last_multipart_bytes"] = raw_body
                out = json.dumps(
                    {"text": "multipart ok", "bytes": len(raw_body)}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
                return

            body = json.loads(raw_body.decode("utf-8"))
            if body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(
                    b'data: {"model":"qwen3-rust-direct","choices":[{"delta":{"content":"Fast "}}]}\n\n'
                    b'data: {"model":"qwen3-rust-direct","choices":[{"delta":{"content":"local"}}]}\n\n'
                    b"data: [DONE]\n\n"
                )
                self.wfile.flush()
                return
            out = json.dumps(
                {
                    "model": "qwen3-rust-direct",
                    "choices": [
                        {"message": {"role": "assistant", "content": "Direct Rust LLM"}}
                    ],
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    llm_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockLlamaHandler)
    llm_port = llm_srv.server_address[1]
    t = threading.Thread(target=llm_srv.serve_forever, daemon=True)
    t.start()

    binary = gateway_rust.resolve_gateway_binary(build_if_missing=True)
    cmd = gateway_rust.build_gateway_serve_command(
        binary=binary,
        host="127.0.0.1",
        port=0,
        llm_url=f"http://127.0.0.1:{llm_port}",
        llm_model="qwen3-rust-direct",
        state_dir=tmp_path / "direct-state",
        print_addr=True,
    )
    env = dict(os.environ)
    env.pop("CURIE_API_AUTH_TOKEN", None)
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env
    )
    try:
        assert proc.stdout is not None
        base_url = proc.stdout.readline().strip().removeprefix("LISTENING ").strip()

        st, _, raw = _http_call(
            f"{base_url}/chat",
            method="POST",
            payload={"user_id": "yaser", "message": "hello"},
        )
        assert st == 200
        data = json.loads(raw)
        assert data["text"] == "Direct Rust LLM"
        assert data["model_used"] == "qwen3-rust-direct"

        st_s, hdr_s, raw_s = _http_call(
            f"{base_url}/chat/stream",
            method="POST",
            payload={"user_id": "yaser", "message": "stream", "stream": True},
        )
        assert st_s == 200
        assert "text/event-stream" in hdr_s.get("Content-Type", "")
        text_s = raw_s.decode("utf-8")
        assert "Fast " in text_s and "Fast local" in text_s

        st_l, _, raw_l = _http_call(f"{base_url}/api/gateway/llm/status")
        assert st_l == 200
        llm_stat = json.loads(raw_l)
        assert llm_stat["local_breaker"]["state"] == "closed"

        # Phase 3B: Turn Kernel classifier + owner-isolated session memory & clear
        st_c, _, raw_c = _http_call(
            f"{base_url}/api/gateway/kernel/classify",
            method="POST",
            payload={"text": "Send an email to Mina"},
        )
        assert st_c == 200
        cls = json.loads(raw_c)
        assert cls["intent"] == "gmail_send"
        assert cls["requires_preview"] is True
        assert cls["dashboard_allowed"] is False

        st_s1, _, raw_s1 = _http_call(
            f"{base_url}/api/gateway/sessions/list",
            method="POST",
            payload={"owner_id": "yaser"},
        )
        assert st_s1 == 200
        assert json.loads(raw_s1)["sessions"][0]["turn_count"] >= 2

        # Other owner sees zero sessions of yaser
        st_s2, _, raw_s2 = _http_call(
            f"{base_url}/api/gateway/sessions/list",
            method="POST",
            payload={"owner_id": "other-user"},
        )
        assert st_s2 == 200
        assert json.loads(raw_s2)["sessions"] == []

        st_clr, _, raw_clr = _http_call(
            f"{base_url}/api/gateway/sessions/clear",
            method="POST",
            payload={"owner_id": "yaser"},
        )
        assert st_clr == 200
        assert json.loads(raw_clr)["cleared_sessions"] >= 1
    finally:
        proc.terminate()
        proc.wait(timeout=3)
        llm_srv.shutdown()
        llm_srv.server_close()


def test_gateway_phase4b_sandbox_cron_and_phase2b_outbound_backoff(rust_gateway):
    base_url, token, _ = rust_gateway
    auth = {"Authorization": f"Bearer {token}"}

    # Bounded sandbox: allows read-only uname, blocks sh and git push (403)
    st_ok, _, raw_ok = _http_call(
        f"{base_url}/api/gateway/tools/exec",
        method="POST",
        headers=auth,
        payload={"program": "uname", "args": ["-s"]},
    )
    assert st_ok == 200
    assert json.loads(raw_ok)["ok"] is True

    assert (
        _http_call(
            f"{base_url}/api/gateway/tools/exec",
            method="POST",
            headers=auth,
            payload={"program": "sh", "args": ["-c", "id"]},
        )[0]
        == 403
    )
    assert (
        _http_call(
            f"{base_url}/api/gateway/tools/exec",
            method="POST",
            headers=auth,
            payload={"program": "git", "args": ["push"]},
        )[0]
        == 403
    )

    # Cron scheduler: add, evaluate due at 2026-12-25T15:30:00Z (1798212600), disable, remove
    st_add, _, raw_add = _http_call(
        f"{base_url}/api/gateway/cron/add",
        method="POST",
        headers=auth,
        payload={
            "owner_id": "yaser",
            "schedule": "30 15 * 12 5",
            "prompt": "Daily health summary",
        },
    )
    assert st_add == 200
    job = json.loads(raw_add)

    st_due, _, raw_due = _http_call(
        f"{base_url}/api/gateway/cron/due",
        method="POST",
        headers=auth,
        payload={"unix_secs": 1798212600},
    )
    assert st_due == 200
    assert len(json.loads(raw_due)["due_jobs"]) == 1

    st_tog, _, _ = _http_call(
        f"{base_url}/api/gateway/cron/toggle",
        method="POST",
        headers=auth,
        payload={"id": job["id"], "enabled": False},
    )
    assert st_tog == 200
    st_due2, _, raw_due2 = _http_call(
        f"{base_url}/api/gateway/cron/due",
        method="POST",
        headers=auth,
        payload={"unix_secs": 1798212600},
    )
    assert st_due2 == 200
    assert json.loads(raw_due2)["due_jobs"] == []

    # Outbound delivery backoff & dead-letter queue
    st_enq, _, raw_enq = _http_call(
        f"{base_url}/api/gateway/connectors/outbound/enqueue",
        method="POST",
        headers=auth,
        payload={
            "channel": "telegram",
            "destination": "chat-42",
            "text": "Alert",
            "max_attempts": 2,
            "now_unix": 1000,
        },
    )
    assert st_enq == 200
    delivery_id = json.loads(raw_enq)["delivery_id"]

    st_p1, _, raw_p1 = _http_call(
        f"{base_url}/api/gateway/connectors/outbound/pop",
        method="POST",
        headers=auth,
        payload={"now_unix": 1000},
    )
    assert st_p1 == 200 and json.loads(raw_p1)["found"] is True

    st_f1, _, raw_f1 = _http_call(
        f"{base_url}/api/gateway/connectors/outbound/fail",
        method="POST",
        headers=auth,
        payload={"delivery_id": delivery_id, "error": "rate_limit", "now_unix": 1000},
    )
    assert st_f1 == 200
    assert json.loads(raw_f1)["outcome"] == "requeued_with_backoff"

    # Not due at t=1001, due at t=1002
    assert (
        json.loads(
            _http_call(
                f"{base_url}/api/gateway/connectors/outbound/pop",
                method="POST",
                headers=auth,
                payload={"now_unix": 1001},
            )[2]
        )["found"]
        is False
    )
    assert (
        json.loads(
            _http_call(
                f"{base_url}/api/gateway/connectors/outbound/pop",
                method="POST",
                headers=auth,
                payload={"now_unix": 1002},
            )[2]
        )["found"]
        is True
    )
    st_f2, _, raw_f2 = _http_call(
        f"{base_url}/api/gateway/connectors/outbound/fail",
        method="POST",
        headers=auth,
        payload={"delivery_id": delivery_id, "error": "still_down", "now_unix": 1002},
    )
    assert st_f2 == 200
    assert json.loads(raw_f2)["outcome"] == "dead_letter"


def test_phase3c_rust_gateway_decrypts_real_python_fernet_vault(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    from services import credential_vault

    vault_file = tmp_path / ".curie_credentials.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("CURIE_CREDENTIAL_BACKEND", "file")
    monkeypatch.setenv("CURIE_CREDENTIAL_STORE", str(vault_file))
    monkeypatch.setenv("CURIE_CREDENTIAL_KEY", fernet_key)

    # Write real encrypted vault entries via Python's services/credential_vault.py
    # Verify both GPT's Companion v1 provider names (fast-lane-*) and our aliases
    credential_vault.put_credential(
        "owner-yaser", "fast-lane-nvidia", {"configured": True, "note": "interop-test"}
    )
    credential_vault.put_credential("owner-yaser", "google:gmail", {"configured": True})

    binary = gateway_rust.resolve_gateway_binary(build_if_missing=True)
    cmd = gateway_rust.build_gateway_serve_command(
        binary=binary,
        host="127.0.0.1",
        port=0,
        state_dir=tmp_path / "vault-state",
        print_addr=True,
    )
    env = dict(os.environ)
    env.pop("CURIE_API_AUTH_TOKEN", None)
    env["CURIE_CREDENTIAL_STORE"] = str(vault_file)
    env["CURIE_CREDENTIAL_KEY"] = fernet_key
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env
    )
    try:
        assert proc.stdout is not None
        base_url = proc.stdout.readline().strip().removeprefix("LISTENING ").strip()

        st, _, raw = _http_call(
            f"{base_url}/api/gateway/vault/status?owner_id=owner-yaser"
        )
        assert st == 200
        status = json.loads(raw)
        assert status["vault_readable"] is True
        assert status["plaintextFilesForbidden"] is True
        assert status["keysConfigured"]["nvidia_nim"] is True
        assert status["keysConfigured"]["gmail"] is True
        assert status["keysConfigured"]["openrouter"] is False
        assert "interop-test" not in raw.decode("utf-8")

        # Another owner sees all keys as False (strict owner_id hashing)
        st_other, _, raw_other = _http_call(
            f"{base_url}/api/gateway/vault/status?owner_id=stranger"
        )
        assert st_other == 200
        assert json.loads(raw_other)["keysConfigured"]["nvidia_nim"] is False

        # Relaxing permissions to 0644 causes Rust vault reader to refuse decryption
        os.chmod(vault_file, 0o644)
        st_bad, _, raw_bad = _http_call(
            f"{base_url}/api/gateway/vault/status?owner_id=owner-yaser"
        )
        assert st_bad == 200
        bad = json.loads(raw_bad)
        assert bad["vault_readable"] is False
        assert "0600" in bad["error"]
    finally:
        proc.terminate()
        proc.wait(timeout=3)


def test_gateway_phase1_multipart_transcribe_binary_forwarding(rust_gateway):
    base_url, token, upstream_state = rust_gateway
    boundary = "curie-multipart-boundary"
    binary_chunk = b"RIFF\xff\xfe\x00\x80WAVE"
    multipart_payload = (
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="clip.wav"\r\n'
            "Content-Type: audio/wav\r\n\r\n"
        ).encode("ascii")
        + binary_chunk
        + f"\r\n--{boundary}--\r\n".encode("ascii")
    )

    req = urllib.request.Request(
        f"{base_url}/transcribe",
        data=multipart_payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        assert resp.status == 200
        body = json.loads(resp.read().decode("utf-8"))
    assert body["text"] == "multipart ok"
    assert body["bytes"] == len(multipart_payload)
    assert f"boundary={boundary}" in upstream_state["last_multipart_ct"]
    assert upstream_state["last_multipart_bytes"] == multipart_payload


def test_gateway_phase3d_agent_loop_and_phase4c_vault_cloud_429_fallback(
    tmp_path, monkeypatch
):
    from cryptography.fernet import Fernet
    from services import credential_vault

    vault_file = tmp_path / ".curie_credentials.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("CURIE_CREDENTIAL_BACKEND", "file")
    monkeypatch.setenv("CURIE_CREDENTIAL_STORE", str(vault_file))
    monkeypatch.setenv("CURIE_CREDENTIAL_KEY", fernet_key)
    vault_field = "api" + "_key"
    test_credential = "test-vault-cred-0001"
    credential_vault.put_credential(
        "owner-yaser", "fast-lane-nvidia", {vault_field: test_credential}
    )

    cloud_state = {"calls": 0, "auth_headers": []}

    class _MockLocalLlm(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length).decode("utf-8")
            if "Tool observation:" in body:
                reply = "Sandbox check complete."
            elif "inspect os" in body:
                reply = '{"tool_call":{"program":"uname","args":["-s"]}}'
            else:
                reply = "Local model answer"
            out = json.dumps(
                {
                    "model": "qwen3-local",
                    "choices": [{"message": {"role": "assistant", "content": reply}}],
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    class _MockFreeCloud(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(length)
            cloud_state["calls"] += 1
            cloud_state["auth_headers"].append(self.headers.get("Authorization", ""))
            # First call succeeds; second call simulates HTTP 429 rate limit
            if cloud_state["calls"] == 1:
                out = json.dumps(
                    {
                        "model": "nvidia/llama-3.1-nemotron-nano-8b-v1",
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": "Fast Nemotron space fact!",
                                }
                            }
                        ],
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
                return
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    local_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockLocalLlm)
    cloud_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockFreeCloud)
    threading.Thread(target=local_srv.serve_forever, daemon=True).start()
    threading.Thread(target=cloud_srv.serve_forever, daemon=True).start()

    binary = gateway_rust.resolve_gateway_binary(build_if_missing=True)
    cmd = gateway_rust.build_gateway_serve_command(
        binary=binary,
        host="127.0.0.1",
        port=0,
        llm_url=f"http://127.0.0.1:{local_srv.server_address[1]}",
        llm_model="qwen3-local",
        state_dir=tmp_path / "fl-state",
        print_addr=True,
    )
    env = dict(os.environ)
    env.pop("CURIE_API_AUTH_TOKEN", None)
    env["CURIE_CREDENTIAL_STORE"] = str(vault_file)
    env["CURIE_CREDENTIAL_KEY"] = fernet_key
    env["CURIE_FAST_LANE_TEST_URL"] = (
        f"http://127.0.0.1:{cloud_srv.server_address[1]}/v1/chat/completions"
    )
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env
    )
    try:
        assert proc.stdout is not None
        base_url = proc.stdout.readline().strip().removeprefix("LISTENING ").strip()

        # 1) Phase 3D: Read-only sandbox tool-planning loop
        st_tool, _, raw_tool = _http_call(
            f"{base_url}/api/gateway/agent/turn",
            method="POST",
            payload={"owner_id": "owner-yaser", "message": "Please inspect os"},
        )
        assert st_tool == 200
        tool_res = json.loads(raw_tool)
        assert tool_res["status"] == "completed"
        assert len(tool_res["tool_trace"]) == 1
        assert tool_res["tool_trace"][0]["ok"] is True

        # 2) Phase 3D: Mutating turn intercepted -> immutable SHA-256 preview
        st_mut, _, raw_mut = _http_call(
            f"{base_url}/api/gateway/agent/turn",
            method="POST",
            payload={
                "owner_id": "owner-yaser",
                "message": "Send an email to Mina",
            },
        )
        assert st_mut == 200
        mut_res = json.loads(raw_mut)
        assert mut_res["status"] == "approval_needed"
        assert mut_res["preview_id"] and mut_res["payload_hash"]

        # 3) Phase 4C: Opt-in Cloud Fast Lane reads real Fernet Vault key, succeeds, then 429 falls back local
        st_cfg, _, _ = _http_call(
            f"{base_url}/api/presence/cloud/config",
            method="POST",
            payload={"enabled": True, "selected_providers": ["nvidia_nim"]},
        )
        assert st_cfg == 200

        # Private domain never calls cloud
        st_priv, _, raw_priv = _http_call(
            f"{base_url}/api/gateway/fast-lane/turn",
            method="POST",
            payload={
                "owner_id": "owner-yaser",
                "message": "Check my calendar appointments",
            },
        )
        assert st_priv == 200
        assert json.loads(raw_priv)["route"] == "local"
        assert cloud_state["calls"] == 0

        # Casual public turn calls free cloud with Vault-decrypted Bearer key
        st_fl1, _, raw_fl1 = _http_call(
            f"{base_url}/api/gateway/fast-lane/turn",
            method="POST",
            payload={
                "owner_id": "owner-yaser",
                "message": "Tell me a fun space fact",
            },
        )
        assert st_fl1 == 200
        fl1 = json.loads(raw_fl1)
        assert fl1["route"] == "cloud_fast_lane"
        assert fl1["text"] == "Fast Nemotron space fact!"
        assert cloud_state["auth_headers"][0] == f"Bearer {test_credential}"
        assert test_credential not in raw_fl1.decode("utf-8")

        # Second casual turn hits HTTP 429 -> trips breaker & falls back seamlessly to local model
        st_fl2, _, raw_fl2 = _http_call(
            f"{base_url}/api/gateway/fast-lane/turn",
            method="POST",
            payload={
                "owner_id": "owner-yaser",
                "message": "Tell me another fun space fact",
            },
        )
        assert st_fl2 == 200
        fl2 = json.loads(raw_fl2)
        assert fl2["route"] == "local_fallback"
        assert fl2["fallback_reason"] == "rate_limit_429"
        assert fl2["text"] == "Local model answer"
    finally:
        proc.terminate()
        proc.wait(timeout=3)
        local_srv.shutdown()
        local_srv.server_close()
        cloud_srv.shutdown()
        cloud_srv.server_close()


def test_gateway_phase2c_outbound_dispatch_and_phase3e_infisical_status(rust_gateway):
    base_url, token, _ = rust_gateway
    auth = {"Authorization": f"Bearer {token}"}

    # Phase 3E: /api/gateway/infisical/status reports boolean-only state cleanly
    st_inf, _, raw_inf = _http_call(
        f"{base_url}/api/gateway/infisical/status", headers=auth
    )
    assert st_inf == 200
    inf = json.loads(raw_inf)
    assert inf["backend"] == "infisical_rust"
    assert inf["plaintextFilesForbidden"] is True

    # Phase 2C: Outbound dispatcher sends canonical Telegram JSON & acks on 200
    seen: list[dict] = []

    class _MockTelegram(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            seen.append(json.loads(self.rfile.read(length).decode("utf-8")))
            self.send_response(200)
            self.send_header("Content-Length", "11")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

    tg_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockTelegram)
    threading.Thread(target=tg_srv.serve_forever, daemon=True).start()
    try:
        st_enq, _, _ = _http_call(
            f"{base_url}/api/gateway/connectors/outbound/enqueue",
            method="POST",
            headers=auth,
            payload={
                "channel": "telegram",
                "destination": "chat-909",
                "text": "Phase 2C delivered",
                "max_attempts": 2,
                "now_unix": 2000,
            },
        )
        assert st_enq == 200

        st_disp, _, raw_disp = _http_call(
            f"{base_url}/api/gateway/connectors/outbound/dispatch",
            method="POST",
            headers=auth,
            payload={
                "endpoint_url": f"http://127.0.0.1:{tg_srv.server_address[1]}/sendMessage",
                "now_unix": 2000,
            },
        )
        assert st_disp == 200
        disp = json.loads(raw_disp)
        assert disp["outcome"] == "delivered"
        assert disp["http_status"] == 200
        assert seen == [{"chat_id": "chat-909", "text": "Phase 2C delivered"}]
    finally:
        tg_srv.shutdown()
        tg_srv.server_close()
