"""Offline bridge integration. Never open the microphone, a network socket or an app."""

import asyncio
import io
import json
import secrets
import stat
import wave

import httpx
import pytest

from agent.tooling.contracts import ToolContext
from agent.tooling.control_tools import EmergencyStopTool
from llm import fast_lane
from memory.repositories import get_repositories
from services.action_previews import preview_store
from services.companion import api, wake
from services.companion.pilot import Pilot
from services.companion.presence import Presence

BASE = "http://test/companion/v1/"
APP = "com.apple.TextEdit"
FOCUS = {"app": APP, "action": "focus"}


@pytest.fixture
def admin(monkeypatch):
    token = secrets.token_hex(32)
    monkeypatch.setenv("CURIE_COMPANION_OWNER_TOKEN", token)
    return {"X-Curie-Owner-Token": token}


@pytest.fixture
async def client(monkeypatch, tmp_path, admin):
    monkeypatch.setenv("ASSISTANT_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("PERSONA_FILE", "curie.json")
    monkeypatch.setenv("CURIE_COMPANION_OWNER", "owner")
    token = secrets.token_hex(32)
    monkeypatch.setenv("CURIE_VOICE_API_TOKEN", token)
    for feature in ("PILOT", "WAKE", "REMOTE_MODELS", "FAST_LANE"):
        monkeypatch.delenv(f"CURIE_{feature}_ENABLED", raising=False)
    monkeypatch.delenv("CURIE_WAKE_PHRASE", raising=False)
    monkeypatch.delenv("CURIE_PILOT_APPS", raising=False)
    from services.trained_voice import api as bridge

    hud = Presence()
    monkeypatch.setattr(api, "presence", hud)
    monkeypatch.setattr(bridge, "presence", hud)
    monkeypatch.setattr(api, "pilot", Pilot())
    monkeypatch.setattr(api, "wake", wake.Wake())
    transport = httpx.ASGITransport(app=bridge.app)
    async with httpx.AsyncClient(
        transport=transport, base_url=BASE, headers={"Authorization": f"Bearer {token}"}
    ) as c:
        yield c
    hud.publish("idle")


async def test_bridge_defaults_and_auth(client, monkeypatch, admin):
    response = await client.get("status")
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["version"] == 1
    assert data["presence"] == {"seq": 0, "state": "idle", "transcript": ""}
    assert data["wake"]["phrase"] == "Curie" and data["wake"]["push_to_talk"]
    assert not any(data[k]["enabled"] for k in ("wake", "pilot", "cloud"))
    assert (
        await client.post("pilot/plans", json={"steps": [FOCUS]})
    ).status_code == 403
    assert (await clip(client, "enroll", admin)).status_code == 403
    assert (
        await client.post("presence", json={"state": "approval-needed"})
    ).status_code == 422
    assert (
        await client.get("status", headers={"Authorization": ""})
    ).status_code == 401
    monkeypatch.delenv("CURIE_VOICE_API_TOKEN")
    assert (await client.get("status")).status_code == 401
    assert (await client.post("pilot/reset", headers=admin)).status_code == 401


async def test_presence_coalesces_and_does_not_leak_other_owners(client, monkeypatch):
    from services.trained_voice import api as bridge

    monkeypatch.setattr(bridge, "voice_session_manager", lambda: None)
    monkeypatch.setattr(bridge, "gate", asyncio.Semaphore(1))
    stream = api.presence.stream()
    assert '"idle"' in await anext(stream)
    async with bridge._visible_operation("stranger", "chat", session_id=None) as (
        _,
        _,
        update,
    ):
        update("thinking", "private")
    assert api.presence.current["seq"] == 0
    async with bridge._visible_operation("owner", "chat", session_id=None) as (
        _,
        _,
        update,
    ):
        assert '"thinking"' in await anext(stream)
        update("speaking", "first")
        update("speaking", "second")
        frame = await anext(stream)
        assert "event: presence" in frame and "second" in frame and "first" not in frame
        await client.post("presence", json={"state": "listening"})
    assert "listening" in await anext(stream)
    with pytest.raises(RuntimeError), api.presence.activity("owner", "thinking"):
        raise RuntimeError
    assert "error" in await anext(stream)
    await stream.aclose()


def wav():
    out = io.BytesIO()
    with wave.open(out, "wb") as f:
        f.setparams((1, 2, 16000, 0, "NONE", ""))
        f.writeframes(b"\x00\x10\x00\xf0" * 16000)
    return out.getvalue()


async def clip(
    client, mode, headers=None, *, data=None, source="microphone", playback="false"
):
    return await client.post(
        "wake/" + mode,
        headers=headers,
        data={"source": source, "playback_active": playback},
        files={"file": ("test.wav", wav() if data is None else data, "audio/wav")},
    )


@pytest.fixture
async def enrolled(client, admin, monkeypatch):
    monkeypatch.setenv("CURIE_WAKE_ENABLED", "true")
    monkeypatch.setenv("CURIE_SPEAKER_THRESHOLD", "0.65")
    speaker = [1.0, 0.0]
    transcript = []

    async def recognize(pcm):
        return transcript.copy()

    monkeypatch.setattr(wake, "_embedding", lambda pcm: speaker.copy())
    monkeypatch.setattr(wake, "_recognize", recognize)
    for index, word in enumerate(("red", "blue", "green"), 1):
        transcript[:] = ["the", "sun", "is", word]
        response = await clip(client, "enroll", admin)
        assert response.json()["samples"] == index
        if index == 1:
            assert (await clip(client, "enroll", admin)).status_code == 422
    assert response.json()["enrolled"]
    return speaker, transcript


async def test_media_invalid_audio_and_owner_checks(client, admin, monkeypatch):
    monkeypatch.setenv("CURIE_WAKE_ENABLED", "true")
    assert (await clip(client, "enroll")).status_code == 403
    assert (await clip(client, "enroll", admin, source="loopback")).status_code == 403
    assert (await clip(client, "enroll", admin, playback="true")).status_code == 403
    assert (await clip(client, "enroll", admin, data=b"audio")).status_code == 422
    assert (await clip(client, "enroll", admin, data=b"x" * 280000)).status_code == 413
    assert (await clip(client, "check")).status_code == 409
    monkeypatch.delenv("CURIE_SPEAKER_MODEL", raising=False)
    assert (await clip(client, "enroll", admin)).status_code == 503
    assert not wake._path().exists()


async def test_private_voiceprint_challenge_other_speaker_and_replay(
    client, enrolled, admin, monkeypatch
):
    speaker, words = enrolled
    path = wake._path()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert "sun" not in path.read_text()
    assert (await clip(client, "enroll", admin)).status_code == 409
    monkeypatch.setenv("CURIE_WAKE_PHRASE", "Hello Curie")
    words[:] = ["curie"]
    assert (await clip(client, "check")).json() == {"accepted": False}
    words[:] = ["hello", "curie"]
    speaker[:] = [0.0, 1.0]
    assert (await clip(client, "check")).json() == {"accepted": False}
    speaker[:] = [1.0, 0.0]
    challenge = (await clip(client, "check")).json()
    assert not challenge["accepted"]
    assert (await clip(client, "verify")).json() == {"accepted": False}
    challenge = (await clip(client, "check")).json()
    words[:] = challenge["challenge"].split()
    assert (await clip(client, "verify")).json() == {"accepted": True}
    assert (await clip(client, "verify")).json() == {"accepted": False}
    api.wake.challenge = (words, 0)
    assert (await clip(client, "verify")).json() == {"accepted": False}
    assert (await client.delete("wake/enroll")).status_code == 403
    assert not (await client.delete("wake/enroll", headers=admin)).json()["enrolled"]
    assert not path.exists()


@pytest.fixture
def pilot(monkeypatch, client):
    monkeypatch.setenv("CURIE_PILOT_ENABLED", "true")
    monkeypatch.setenv("CURIE_PILOT_APPS", APP)


async def plan(client, steps=None):
    result = await client.post(
        "pilot/plans", json={"dry_run": False, "steps": steps or [FOCUS]}
    )
    data = result.json()
    assert data["status"] == "approval-needed"
    return {k: data[k] for k in ("id", "payload_hash", "approval_token")} | {
        "approve": True
    }


@pytest.mark.parametrize("target", ["Send", "Delete", "Buy", "Install", "Save"])
async def test_each_button_requires_owner_approval_and_single_use(
    client, pilot, admin, target
):
    steps = [FOCUS, {"app": APP, "action": "press", "target": target}]
    decision = await plan(client, steps)
    assert api.presence.current["state"] == "approval-needed"
    step = {"id": decision["id"], "index": 0}
    assert (
        await client.post("pilot/next", headers=admin, json=step)
    ).status_code == 409
    assert (await client.post("pilot/decide", json=decision)).status_code == 403
    response = await client.post("pilot/decide", headers=admin, json=decision)
    assert response.json()["steps"] == steps
    assert api.presence.current["state"] == "tool-running"
    assert (
        await client.post("pilot/decide", headers=admin, json=decision)
    ).status_code == 409
    assert (await client.post("pilot/next", json=step)).status_code == 403
    assert (
        await client.post("pilot/next", headers=admin, json=dict(step, index=1))
    ).status_code == 409
    for i, expected in enumerate(steps):
        body = dict(step, index=i)
        assert (await client.post("pilot/next", headers=admin, json=body)).json()[
            "step"
        ] == expected
        assert (
            await client.post("pilot/next", headers=admin, json=body)
        ).status_code == 409
    result = {"id": step["id"], "outcome": "completed"}
    assert (await client.post("pilot/result", headers=admin, json=result)).json()[
        "status"
    ] == "reported"
    audit = get_repositories().audits.list("owner")
    assert audit[0]["status"] == "client_report"
    assert decision["approval_token"] not in str(audit)
    assert api.presence.current["state"] == "idle"


async def test_dry_run_allowlist_and_no_text_entry(client, pilot):
    result = (await client.post("pilot/plans", json={"steps": [FOCUS]})).json()
    assert result["status"] == "dry-run" and "approval_token" not in result
    assert (
        await client.post(
            "pilot/plans", json={"steps": [dict(FOCUS, app="com.apple.Terminal")]}
        )
    ).status_code == 403
    for action in [
        dict(FOCUS, action="type", text="password"),
        dict(FOCUS, action="press", target="4111 1111 1111 1111"),
        dict(FOCUS, action="press", target="Send", value="secret"),
        dict(FOCUS, action="script"),
        dict(FOCUS, target="Save"),
    ]:
        response = await client.post("pilot/plans", json={"steps": [action]})
        assert response.status_code == 422 and "secret" not in response.text


async def test_screenshot_and_rejection(client, pilot, admin):
    decision = await plan(client, [dict(FOCUS, action="screenshot")])
    assert (
        await client.post("pilot/decide", headers=admin, json=decision)
    ).status_code == 403
    deny = dict(decision, approve=False)
    assert (await client.post("pilot/decide", headers=admin, json=deny)).json()[
        "status"
    ] == "rejected"
    decision["screenshot_consent"] = True
    assert (
        await client.post("pilot/decide", headers=admin, json=decision)
    ).status_code == 409
    decision = await plan(client, [dict(FOCUS, action="screenshot")])
    assert (
        await client.post(
            "pilot/decide", headers=admin, json=dict(decision, screenshot_consent=True)
        )
    ).json()["status"] == "authorized"


async def test_preview_tamper_stop_and_reset(client, pilot, admin, monkeypatch):
    decision = await plan(client)
    path = preview_store._path("owner", decision["id"])
    data = json.loads(path.read_text())
    data["payload"]["steps"].append(FOCUS)
    path.write_text(json.dumps(data))
    assert (
        await client.post("pilot/decide", headers=admin, json=decision)
    ).status_code == 409
    pending = await plan(client)
    active = await plan(client)
    assert (
        await client.post("pilot/decide", headers=admin, json=active)
    ).status_code == 200
    step = {"id": active["id"], "index": 0}
    monkeypatch.setenv("CURIE_PILOT_APPS", "")
    assert (
        await client.post("pilot/next", headers=admin, json=step)
    ).status_code == 403
    monkeypatch.setenv("CURIE_PILOT_APPS", APP)
    assert (await client.post("pilot/stop")).json()["stopped"]
    assert Pilot().status()["stopped"]
    assert (await client.post("pilot/reset")).status_code == 403
    assert not (await client.post("pilot/reset", headers=admin)).json()["stopped"]
    assert (
        await client.post("pilot/next", headers=admin, json=step)
    ).status_code == 409
    assert (
        await client.post("pilot/decide", headers=admin, json=pending)
    ).status_code == 409


async def test_existing_agent_stop_is_scoped(client, pilot):
    await EmergencyStopTool().execute({}, ToolContext("other"))
    assert not api.pilot.status()["stopped"]
    await EmergencyStopTool().execute({}, ToolContext("owner"))
    assert api.pilot.status()["stopped"]


@pytest.fixture
def cloud(monkeypatch, client):
    monkeypatch.setenv("CURIE_REMOTE_MODELS_ENABLED", "true")
    monkeypatch.setenv("CURIE_FAST_LANE_ENABLED", "true")
    local = []
    sent = []

    def local_model(message):
        local.append(message)
        return "local answer"

    def intercept(request):
        sent.append(request)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "provider answer"}}]}
        )

    real_client = httpx.AsyncClient

    def mock_client(**options):
        assert not options["trust_env"] and not options["follow_redirects"]
        return real_client(transport=httpx.MockTransport(intercept), **options)

    monkeypatch.setattr(fast_lane, "_local", local_model)
    monkeypatch.setattr(
        fast_lane, "_credential", lambda provider: secrets.token_hex(32)
    )
    monkeypatch.setattr(httpx, "AsyncClient", mock_client)
    return local, sent


@pytest.mark.parametrize("provider", ["nvidia", "openrouter"])
async def test_only_fixed_public_prompt_leaves_machine(client, cloud, provider, admin):
    local, sent = cloud
    body = {"message": "Tell ME a joke!", "provider": provider, "opt_in": True}
    preview = (await client.post("casual/preview", json=body)).json()
    assert not sent and preview["public_prompt"] == "Tell a short clean joke."
    result = (await client.post("casual", json=body)).json()
    assert result["text"] == "provider answer"
    assert result["routing"]["provider"] == provider and result["routing"]["attempted"]
    assert result["routing"]["latency_ms"] >= 0
    assert not local and len(sent) == 1
    request = sent[0]
    assert str(request.url) == fast_lane.PROVIDERS[provider][0]
    assert json.loads(request.content) == {
        "model": fast_lane.PROVIDERS[provider][1],
        "messages": [{"role": "user", "content": preview["public_prompt"]}],
        "max_tokens": 256,
        "stream": False,
    }
    assert request.headers["Authorization"].startswith("Bearer ")
    assert "x-curie-owner-token" not in request.headers
    assert (await client.post("casual/stop")).status_code == 403
    assert (await client.post("casual/stop", headers=admin)).status_code == 200
    assert (await client.post("casual", json=body)).json()["routing"][
        "reason"
    ] == "disabled"
    assert len(sent) == 1 and local == [body["message"]]


async def test_unknown_or_private_turns_never_resolve_keys(client, cloud, monkeypatch):
    local, sent = cloud
    monkeypatch.setattr(
        fast_lane, "_credential", lambda p: pytest.fail("should not look up key")
    )
    body = {"message": "hello", "provider": "nvidia"}
    assert (await client.post("casual", json=body)).json()["routing"][
        "reason"
    ] == "no-consent"
    body["opt_in"] = True
    for message in [
        "my name is John",
        "Tell me a joke about my email",
        "hello\ncalendar",
        "file.txt",
        "hello@example.org",
        "hello\u200b",
        "tool evidence",
        "password=example",
        "remember me",
        "hello 123",
    ]:
        route = (await client.post("casual", json=dict(body, message=message))).json()[
            "routing"
        ]
        assert route["reason"] == "private-or-unknown" and not route["attempted"]
        assert local[-1] == message
    for extra in (
        {"memory": "private"},
        {"opt_in": "true"},
        {"provider": "paid"},
        {"tools": []},
        {"history": []},
        {"model": "anything"},
    ):
        assert (await client.post("casual", json=body | extra)).status_code == 422
    monkeypatch.delenv("CURIE_REMOTE_MODELS_ENABLED")
    assert (await client.post("casual", json=body)).json()["routing"][
        "reason"
    ] == "disabled"
    assert not sent


@pytest.mark.parametrize("status", [429, 500, 302, 401])
async def test_provider_failure_falls_back_once(client, cloud, monkeypatch, status):
    local, sent = cloud

    async def post(self, url, **kwargs):
        request = httpx.Request("POST", url)
        sent.append(request)
        return httpx.Response(status, request=request)

    monkeypatch.setattr(type(client), "post", post)
    body = {"message": "hello", "provider": "openrouter", "opt_in": True}
    result = (await client.request("POST", "casual", json=body)).json()
    assert result["routing"]["reason"] == (
        "rate-limit" if status == 429 else "unavailable"
    )
    assert result["routing"]["provider"] == "local" and result["routing"]["attempted"]
    assert len(sent) == 1 and local == ["hello"]


async def test_only_vault_free_only_credentials(monkeypatch, client):
    from services import credential_vault

    record = {"api_key": secrets.token_hex(32)}

    def read(user, name):
        assert (user, name) == ("owner", "fast-lane-nvidia")
        return record

    monkeypatch.setattr(credential_vault, "get_credential", read)
    monkeypatch.setenv("NVIDIA_API_KEY", secrets.token_hex(32))
    assert fast_lane._credential("nvidia") is None
    record["free_only"] = True
    assert fast_lane._credential("nvidia") == record["api_key"]


async def test_agent_proposes_over_loopback_but_cannot_approve(
    client, admin, pilot, monkeypatch
):
    from agent.tooling.registry import _build_runtime_registry
    from services.trained_voice import api as bridge

    registry = _build_runtime_registry()
    args = {"dry_run": False, "steps": [FOCUS]}
    monkeypatch.setenv("CURIE_COMPANION_PORT", "8010")
    requests = []
    real_client = httpx.AsyncClient

    async def observe(request):
        requests.append(request)

    def intercept(**kwargs):
        assert not kwargs["trust_env"] and not kwargs["follow_redirects"]
        return real_client(
            transport=httpx.ASGITransport(app=bridge.app),
            event_hooks={"request": [observe]},
            **kwargs,
        )

    monkeypatch.setattr(httpx, "AsyncClient", intercept)
    with pytest.raises(PermissionError):
        await registry.execute("mac_pilot_preview", args, ToolContext("other"))
    result = await registry.execute("mac_pilot_preview", args, ToolContext("owner"))
    assert len(requests) == 1
    assert str(requests[0].url) == "http://127.0.0.1:8010/companion/v1/pilot/plans"
    assert "x-curie-owner-token" not in requests[0].headers
    assert result.data["status"] == "approval-needed"
    assert "approval_token" not in result.data
    assert (await client.get("pilot/pending")).status_code == 403
    pending = (await client.get("pilot/pending", headers=admin)).json()["plans"]
    assert pending[0]["id"] == result.data["id"]
    assert api.pilot.active is None
    monkeypatch.delenv("CURIE_PILOT_ENABLED")
    assert "mac_pilot_preview" not in _build_runtime_registry().names()


async def test_expired_and_crossed_approvals_fail_closed(client, admin, pilot):
    first = await plan(client)
    second = await plan(client)
    crossed = dict(first, approval_token=second["approval_token"])
    assert (
        await client.post("pilot/decide", headers=admin, json=crossed)
    ).status_code == 409
    path = preview_store._path("owner", first["id"])
    preview = json.loads(path.read_text())
    preview["expires_at"] = "2000-01-01T00:00:00+00:00"
    path.write_text(json.dumps(preview))
    assert (
        await client.post("pilot/decide", headers=admin, json=first)
    ).status_code == 409
    assert (
        await client.post("pilot/decide", headers=admin, json=second)
    ).status_code == 200
    api.pilot.active["expires_at"] = preview["expires_at"]
    assert (
        await client.post(
            "pilot/next", headers=admin, json={"id": second["id"], "index": 0}
        )
    ).status_code == 409


async def test_real_wav_adapter_and_temporary_file_cleanup(
    client, monkeypatch, tmp_path, admin
):
    from pathlib import Path
    from services.trained_voice import warm_worker

    monkeypatch.setenv("CURIE_WAKE_ENABLED", "true")
    model = tmp_path / "local.onnx"
    model.touch()
    monkeypatch.setenv("CURIE_SPEAKER_MODEL", str(model))
    captures = []

    class Extractor:
        def create_stream(self):
            return self

        def accept_waveform(self, sample_rate, waveform):
            assert sample_rate == 16000 and waveform.shape == (32000,)

        def input_finished(self):
            self.ready = True

        def is_ready(self, stream):
            return stream.ready

        def compute(self, stream):
            return [3, 4]

    class Worker:
        async def transcribe(self, path, language, timeout):
            captures.append(Path(path))
            assert language == "en" and timeout == 15
            assert stat.S_IMODE(Path(path).stat().st_mode) == 0o600
            assert Path(path).read_bytes() == wav()
            if len(captures) == 2:
                raise RuntimeError("worker unavailable")
            return {"text": "Red, green, blue."}

    monkeypatch.setattr(wake, "_extractor", lambda path: Extractor())
    monkeypatch.setattr(warm_worker, "recognition_worker", lambda *args: Worker())
    assert (
        await clip(client, "enroll", admin, data=wav() + b"unused metadata")
    ).status_code == 200
    assert wake._load()[0]["vector"] == pytest.approx([0.6, 0.8])
    assert (await clip(client, "enroll", admin)).status_code == 503
    assert len(captures) == 2 and not any(path.exists() for path in captures)
    wake._path().chmod(0o644)
    assert (await clip(client, "enroll", admin)).status_code == 503


async def test_missing_vault_and_timeout_are_local(client, cloud, monkeypatch):
    local, sent = cloud
    body = {"message": "hello", "provider": "openrouter", "opt_in": True}

    def unavailable(provider):
        raise RuntimeError("private vault error")

    monkeypatch.setattr(fast_lane, "_credential", unavailable)
    response = await client.post("casual", json=body)
    assert response.json()["routing"]["reason"] == "no-free-credential"
    assert "vault error" not in response.text
    monkeypatch.setattr(fast_lane, "_credential", lambda p: secrets.token_hex(32))

    async def timeout(*args):
        raise asyncio.TimeoutError

    monkeypatch.setattr(fast_lane, "_cloud", timeout)
    response = await client.post("casual", json=body)
    assert response.json()["routing"]["reason"] == "unavailable"
    assert local == ["hello", "hello"] and not sent


async def test_double_failure_preserves_provider_disclosure(client, cloud, monkeypatch):
    async def unavailable(*args):
        raise httpx.ConnectError("private provider detail")

    monkeypatch.setattr(fast_lane, "_cloud", unavailable)
    monkeypatch.setattr(
        fast_lane, "_local", lambda message: "[Error: private model detail]"
    )
    body = {"message": "hello", "provider": "openrouter", "opt_in": True}
    response = await client.post("casual", json=body)
    assert response.status_code == 503
    assert response.json()["routing"]["attempted"]
    assert response.json()["routing"]["requested"] == "openrouter"
    assert response.json()["text"] == "" and "private" not in response.text
    assert api.presence.current["state"] == "error"
