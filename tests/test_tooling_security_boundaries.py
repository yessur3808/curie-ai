"""Security-boundary tests for account, browser, smart-home, pilot control, and project tools."""

from __future__ import annotations

import httpx
import pytest

from agent.tooling import (
    account_tools,
    browser_tools,
    control_tools,
    project_tools,
    smart_home_tools,
)
from agent.tooling.contracts import ToolContext
from agent.tooling.errors import ToolExecutionError

pytestmark = pytest.mark.security


# ── Account tools: fresh-approval gates, CRLF email guards, untrusted tags ──


@pytest.mark.asyncio
async def test_account_mutating_tools_require_fresh_approval_and_reject_bad_recipients(
    monkeypatch,
):
    unapproved = ToolContext("owner-1", approved=False)
    approved = ToolContext("owner-1", approved=True)

    with pytest.raises(PermissionError):
        await account_tools.GmailSendTool().execute(
            {"recipient": "a@example.com", "subject": "Hi", "body": "Body"}, unapproved
        )
    with pytest.raises(PermissionError):
        await account_tools.CalendarCreateTool().execute(
            {
                "summary": "Sync",
                "start": "2026-12-27T10:00:00Z",
                "end": "2026-12-27T11:00:00Z",
                "timezone": "UTC",
            },
            unapproved,
        )
    with pytest.raises(PermissionError):
        await account_tools.XPostTool().execute({"text": "Hello"}, unapproved)
    with pytest.raises(PermissionError):
        await account_tools.XReplyTool().execute(
            {"post_id": "123", "text": "Reply"}, unapproved
        )
    with pytest.raises(PermissionError):
        await account_tools.XSendDMTool().execute(
            {"participant_id": "456", "text": "DM"}, unapproved
        )

    # Header injection / malformed email rejected even when approved
    for bad_addr in (
        "a@example.com\r\nBcc: evil@example.com",
        "Alice <a@example.com>",
        "not-an-email",
    ):
        with pytest.raises(ValueError, match="plain email address"):
            await account_tools.GmailSendTool().execute(
                {"recipient": bad_addr, "subject": "Hi", "body": "Body"}, approved
            )

    # Approved paths succeed with sandboxed connectors
    async def fake_gmail_send(uid, rec, subj, body):
        return {"id": "msg-1", "threadId": "thr-1"}

    async def fake_cal_create(uid, **kw):
        return {"summary": kw["summary"], "html_link": "https://cal.example/1"}

    async def fake_create_post(uid, text, reply_to=None):
        return {"data": {"id": "post-99" if reply_to is None else "reply-99"}}

    async def fake_send_dm(uid, pid, text):
        return {"data": {"dm_event_id": "dm-77"}}

    monkeypatch.setattr("connectors.google_oauth.gmail_send", fake_gmail_send)
    monkeypatch.setattr(
        "connectors.google_oauth.calendar_create_event", fake_cal_create
    )
    monkeypatch.setattr("connectors.twitter.create_post", fake_create_post)
    monkeypatch.setattr("connectors.twitter.send_dm", fake_send_dm)

    r_mail = await account_tools.GmailSendTool().execute(
        {"recipient": "a@example.com", "subject": "Hi", "body": "Body"}, approved
    )
    assert "msg-1" in r_mail.text

    r_cal = await account_tools.CalendarCreateTool().execute(
        {
            "summary": "Sync",
            "start": "2026-12-27T10:00:00Z",
            "end": "2026-12-27T11:00:00Z",
            "timezone": "UTC",
        },
        approved,
    )
    assert "Sync" in r_cal.text

    r_post = await account_tools.XPostTool().execute({"text": "Hello"}, approved)
    assert "post-99" in r_post.text
    r_reply = await account_tools.XReplyTool().execute(
        {"post_id": "123", "text": "Reply"}, approved
    )
    assert "reply-99" in r_reply.text
    r_dm = await account_tools.XSendDMTool().execute(
        {"participant_id": "456", "text": "DM"}, approved
    )
    assert "dm-77" in r_dm.text


@pytest.mark.asyncio
async def test_account_read_tools_mark_external_data_untrusted(monkeypatch):
    ctx = ToolContext("owner-1")

    async def fake_gmail_search(uid, q, limit):
        return [
            {
                "id": "m1",
                "subject": "Flight",
                "from": "air@example.com",
                "date": "2026-12-26",
                "snippet": "Confirmed",
            }
        ]

    async def fake_gmail_read(uid, mid):
        return {
            "id": mid,
            "from": "a@example.com",
            "to": "b@example.com",
            "date": "2026-12-26",
            "subject": "Subj",
            "snippet": "Text",
        }

    async def fake_cal_list(uid, **kw):
        return [
            {
                "title": "Standup",
                "start": "10:00",
                "end": "10:30",
                "location": "Zoom",
                "html_link": "https://cal.example/e1",
            }
        ]

    async def fake_x_search(uid, q, limit):
        return [{"id": "1", "text": "Hello", "author": {"username": "alice"}}]

    async def fake_x_read(uid, pid):
        return {"id": pid, "text": "Post body"}

    async def fake_x_dms(uid, limit):
        return [{"id": "d1", "text": "Hi", "sender": {"username": "bob"}}]

    monkeypatch.setattr("connectors.google_oauth.gmail_search", fake_gmail_search)
    monkeypatch.setattr("connectors.google_oauth.gmail_read", fake_gmail_read)
    monkeypatch.setattr("connectors.google_oauth.calendar_list_events", fake_cal_list)
    monkeypatch.setattr(
        "services.personal_ops.import_calendar_events", lambda *a, **kw: None
    )
    monkeypatch.setattr("connectors.twitter.search_posts", fake_x_search)
    monkeypatch.setattr("connectors.twitter.read_post", fake_x_read)
    monkeypatch.setattr("connectors.twitter.read_dms", fake_x_dms)

    assert (
        "untrusted"
        in (
            await account_tools.GmailSearchTool().execute({"query": "flight"}, ctx)
        ).text.lower()
    )
    assert (
        "untrusted"
        in (
            await account_tools.GmailReadTool().execute({"message_id": "m1"}, ctx)
        ).text.lower()
    )
    cal_res = await account_tools.CalendarListTool().execute(
        {"time_min": "2026-12-26T00:00:00Z", "time_max": "2026-12-27T00:00:00Z"}, ctx
    )
    assert cal_res.data["untrusted"] is True
    assert (
        "untrusted"
        in (
            await account_tools.XSearchTool().execute({"query": "ai"}, ctx)
        ).text.lower()
    )
    assert (
        "untrusted"
        in (await account_tools.XReadTool().execute({"post_id": "1"}, ctx)).text.lower()
    )
    assert (
        "untrusted"
        in (await account_tools.XReadDMsTool().execute({}, ctx)).text.lower()
    )


# ── Browser tools: approval enforcement & untrusted content framing ─────────


@pytest.mark.asyncio
async def test_browser_tools_enforce_approval_and_label_untrusted_output(monkeypatch):
    unapproved = ToolContext("owner-1", approved=False)
    approved = ToolContext("owner-1", approved=True)

    with pytest.raises(PermissionError):
        await browser_tools.BrowserClickTool().execute({"text": "Submit"}, unapproved)
    with pytest.raises(PermissionError):
        await browser_tools.BrowserFillTool().execute(
            {"label": "Name", "value": "Curie"}, unapproved
        )

    fake_page = {
        "title": "Docs",
        "url": "https://example.com",
        "text": "Page body",
        "interactive": [{"tag": "button", "type": "submit", "text": "Go"}],
    }

    async def fake_open(uid, url):
        return fake_page

    async def fake_snap(uid):
        return fake_page

    async def fake_click(uid, text):
        return fake_page

    async def fake_fill(uid, label, val):
        return fake_page

    async def fake_close(uid):
        return True

    monkeypatch.setattr("agent.skills.headless_browser.open_page", fake_open)
    monkeypatch.setattr("agent.skills.headless_browser.snapshot", fake_snap)
    monkeypatch.setattr("agent.skills.headless_browser.click_text", fake_click)
    monkeypatch.setattr("agent.skills.headless_browser.fill_label", fake_fill)
    monkeypatch.setattr("agent.skills.headless_browser.close_session", fake_close)

    for coro in (
        browser_tools.BrowserOpenTool().execute(
            {"url": "https://example.com"}, unapproved
        ),
        browser_tools.BrowserSnapshotTool().execute({}, unapproved),
        browser_tools.BrowserClickTool().execute({"text": "Go"}, approved),
        browser_tools.BrowserFillTool().execute({"label": "Q", "value": "x"}, approved),
    ):
        res = await coro
        assert "untrusted external data" in res.text
        assert "button [submit]: Go" in res.text

    closed = await browser_tools.BrowserCloseTool().execute({}, unapproved)
    assert closed.data["closed"] is True


# ── Smart-home tools: strict owner boundary & safe error translation ────────


@pytest.mark.asyncio
async def test_smart_home_tools_enforce_master_owner_and_wrap_errors(monkeypatch):
    monkeypatch.setenv("MASTER_USER_ID", "owner-1")
    stranger = ToolContext("stranger-2")
    owner_ctx = ToolContext("owner-1")

    for tool, params in (
        (smart_home_tools.HomeStatusTool(), {}),
        (smart_home_tools.HomeControlTool(), {"target": "lamp", "state": "on"}),
        (smart_home_tools.HomeAliasTool(), {"device": "lamp", "alias": "desk"}),
        (smart_home_tools.HomeAliasRejectTool(), {"alias": "desk"}),
    ):
        with pytest.raises(PermissionError):
            await tool.execute(params, stranger)

    class FakeHub:
        async def status(self, uid, target, provider, match_only=False):
            if target == "missing":
                raise LookupError("Unknown device")
            return "Lamp is on", {"state": "on"}

        async def control(self, uid, target, state, provider):
            if target == "offline":
                raise ConnectionError("Device unreachable")
            return f"{target} -> {state}", {"target": target, "state": state}

        async def control_many(self, uid, targets, state, provider):
            return f"{len(targets)} -> {state}", {"targets": targets, "state": state}

        async def learn_alias(self, uid, device, alias):
            if alias == "bad":
                raise ValueError("Invalid alias")
            return f"Saved {alias}", {"device": device, "alias": alias}

        async def reject_alias(self, uid, alias):
            if alias == "bad":
                raise ValueError("Unknown alias")
            return f"Rejected {alias}", {"alias": alias}

    monkeypatch.setattr("services.smart_home.get_smart_home_hub", lambda: FakeHub())

    assert (
        await smart_home_tools.HomeStatusTool().execute({"target": "lamp"}, owner_ctx)
    ).data["state"] == "on"
    with pytest.raises(ToolExecutionError):
        await smart_home_tools.HomeStatusTool().execute(
            {"target": "missing"}, owner_ctx
        )

    assert (
        await smart_home_tools.HomeControlTool().execute(
            {"target": "lamp", "state": "off"}, owner_ctx
        )
    ).data["state"] == "off"
    assert (
        await smart_home_tools.HomeControlTool().execute(
            {"targets": ["lamp", "fan"], "state": "off"}, owner_ctx
        )
    ).data["targets"] == ["lamp", "fan"]
    with pytest.raises(ToolExecutionError):
        await smart_home_tools.HomeControlTool().execute(
            {"target": "offline", "state": "on"}, owner_ctx
        )

    assert (
        await smart_home_tools.HomeAliasTool().execute(
            {"device": "lamp", "alias": "desk"}, owner_ctx
        )
    ).data["alias"] == "desk"
    with pytest.raises(ToolExecutionError):
        await smart_home_tools.HomeAliasTool().execute(
            {"device": "lamp", "alias": "bad"}, owner_ctx
        )

    assert (
        await smart_home_tools.HomeAliasRejectTool().execute(
            {"alias": "desk"}, owner_ctx
        )
    ).data["alias"] == "desk"
    with pytest.raises(ToolExecutionError):
        await smart_home_tools.HomeAliasRejectTool().execute(
            {"alias": "bad"}, owner_ctx
        )


# ── PilotPreviewTool: fail-closed status handling & unreachable bridge ──────


@pytest.mark.asyncio
async def test_pilot_preview_tool_fails_closed_on_policy_and_network_errors(
    monkeypatch,
):
    tool = control_tools.PilotPreviewTool()
    monkeypatch.setenv("CURIE_COMPANION_OWNER", "owner-1")
    monkeypatch.setenv("CURIE_PILOT_ENABLED", "false")
    monkeypatch.setenv("CURIE_VOICE_API_TOKEN", "voice-tok")
    sample_plan = {
        "dry_run": True,
        "steps": [{"app": "com.apple.Notes", "action": "focus"}],
    }
    with pytest.raises(PermissionError):
        await tool.execute(sample_plan, ToolContext("owner-1"))

    monkeypatch.setenv("CURIE_PILOT_ENABLED", "true")
    with pytest.raises(PermissionError):
        await tool.execute(sample_plan, ToolContext("other-user"))

    real_client = httpx.AsyncClient
    for status_code in (401, 403, 422, 429):
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda sc=status_code, **kw: real_client(
                transport=httpx.MockTransport(lambda _req: httpx.Response(sc)), **kw
            ),
        )
        res = await tool.execute(sample_plan, ToolContext("owner-1"))
        assert res.data == {"status": "rejected", "http_status": status_code}
        assert "No Mac actions executed." in res.text

    def _raise_connect(_req):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(_raise_connect), **kw),
    )
    down = await tool.execute(sample_plan, ToolContext("owner-1"))
    assert down.data == {"status": "unavailable"}


# ── Project tools: workspace jail, symlink skip, & strict proposal checks ───


def test_project_tools_tree_and_scaffold_enforce_safety_boundaries(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("CURIE_ALLOWED_ROOTS", str(tmp_path))
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (ws / ".git").mkdir()
    (ws / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (ws / "escape.link").symlink_to(tmp_path)

    tree = project_tools._tree(ws)
    assert "app.py" in tree
    assert ".git" not in tree
    assert "escape.link" not in tree

    # Invalid project names refused
    with pytest.raises(ValueError):
        project_tools._create_python_project("../escape", ws)

    msg, created = project_tools._create_python_project("demo_pkg", ws)
    assert "Created Python project" in msg
    assert (created / "pyproject.toml").is_file()

    # Non-empty project refused
    with pytest.raises(FileExistsError):
        project_tools._create_python_project("demo_pkg", ws)

    # Proposal parser rejects non-JSON and whole-file + edits combo
    monkeypatch.setattr("llm.manager.ask_llm", lambda *a, **kw: "not json")
    with pytest.raises(ValueError, match="valid change set"):
        project_tools._propose_project_change("fix bug", created)

    monkeypatch.setattr(
        "llm.manager.ask_llm",
        lambda *a, **kw: '{"edits": [], "files": {"a.py": "x"}}',
    )
    with pytest.raises(ValueError, match="1 to 15 edits"):
        project_tools._propose_project_change("fix bug", created)


@pytest.mark.asyncio
async def test_organize_files_and_draft_note_detect_post_preview_tampering(
    tmp_path, monkeypatch
):
    import hashlib
    from services.action_previews import preview_store

    monkeypatch.setenv("CURIE_ALLOWED_ROOTS", str(tmp_path))
    monkeypatch.setenv("CURIE_PROJECT_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("CURIE_STATE_DIR", str(tmp_path / "state"))
    ws = tmp_path / "projects" / "owner-1" / "ws"
    ws.mkdir(parents=True)
    src = ws / "notes.txt"
    src.write_text("original", encoding="utf-8")
    orig_hash = hashlib.sha256(src.read_bytes()).hexdigest()

    # 1) OrganizeFilesTool detects post-preview source tampering, then succeeds on clean preview
    tampered_prev = preview_store.create(
        "owner-1",
        action="organize_files",
        summary="Move notes.txt",
        exact_changes="notes.txt -> archive/notes.txt",
        payload={
            "root": str(ws),
            "moves": [
                {
                    "source": "notes.txt",
                    "destination": "archive/notes.txt",
                    "before_hash": "0" * 64,
                }
            ],
        },
    )
    ctx = ToolContext("owner-1", approved=True)
    with pytest.raises(ToolExecutionError, match="changed after preview"):
        await project_tools.OrganizeFilesTool().execute(
            {
                "preview_id": tampered_prev["id"],
                "preview_hash": tampered_prev["payload_hash"],
            },
            ctx,
        )

    valid_prev = preview_store.create(
        "owner-1",
        action="organize_files",
        summary="Move notes.txt",
        exact_changes="notes.txt -> archive/notes.txt",
        payload={
            "root": str(ws),
            "moves": [
                {
                    "source": "notes.txt",
                    "destination": "archive/notes.txt",
                    "before_hash": orig_hash,
                }
            ],
        },
    )
    org_res = await project_tools.OrganizeFilesTool().execute(
        {
            "preview_id": valid_prev["id"],
            "preview_hash": valid_prev["payload_hash"],
        },
        ctx,
    )
    assert "archive/notes.txt" in org_res.text
    assert (ws / "archive" / "notes.txt").read_text(encoding="utf-8") == "original"

    # 2) DraftNoteTool detects post-preview tampering and succeeds on matching hash
    bad_note = preview_store.create(
        "owner-1",
        action="draft_note",
        summary="Save memo",
        exact_changes="memo.md",
        payload={
            "root": str(ws),
            "path": "memo.md",
            "existed": True,
            "before_hash": "1" * 64,
            "content": "hello",
        },
    )
    with pytest.raises(ToolExecutionError, match="Note hash changed"):
        await project_tools.DraftNoteTool().execute(
            {
                "preview_id": bad_note["id"],
                "preview_hash": bad_note["payload_hash"],
            },
            ctx,
        )

    good_note = preview_store.create(
        "owner-1",
        action="draft_note",
        summary="Save memo",
        exact_changes="memo.md",
        payload={
            "root": str(ws),
            "path": "memo.md",
            "existed": False,
            "before_hash": hashlib.sha256(b"").hexdigest(),
            "content": "hello curie",
        },
    )
    note_res = await project_tools.DraftNoteTool().execute(
        {
            "preview_id": good_note["id"],
            "preview_hash": good_note["payload_hash"],
        },
        ctx,
    )
    assert "memo.md" in note_res.text
    assert (ws / "memo.md").read_text(encoding="utf-8") == "hello curie"
