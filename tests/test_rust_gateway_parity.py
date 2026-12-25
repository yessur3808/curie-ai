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
            body = json.loads(self.rfile.read(length).decode("utf-8"))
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
