"""Regression tests for the exact Telegram chat issues reported by the user:
1. Replying 'You can stop these' to Curie's discoveries must disable ONLY ai_scout,
   never morning weather briefs, and actually persist ai_scout_enabled=False.
2. Telegram text reply_to_message context must be forwarded into ChatWorkflow.
3. Self-enhancement must fix issues surgically (1-5 line diffs on 500-950 line files)
   instead of failing with full-file 951-line rewrite errors, and never push noisy
   or stale commit alerts.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

# ── 1 & 2: Targeted Brief/Discovery Opt-Out & Telegram Reply Context ───────


class TestTargetedBriefControls:
    def test_reply_to_discoveries_stops_only_ai_scout_and_keeps_weather(self):
        from agent.workflow_controls import dispatch_deterministic_controls
        from memory.users import UserManager

        owner = "owner-brief-1"
        UserManager.update_user_profile(
            owner,
            {
                "ai_scout_enabled": True,
                "morning_weather_enabled": True,
                "portfolio_briefs_enabled": True,
                "weather_updates_disabled": True,
                "news_updates_disabled": True,
            },
        )
        discoveries_quote = (
            "Curie’s discoveries · 1/1\n"
            "Tech espresso, monsieur. Small cup, useful kick.\n"
            "OpenAI: How Meesho lets AI clear low-risk pull requests"
        )
        weather_msg = (
            "Bonjour, Hong Kong — 17–21°C; currently 20°C. "
            "Light jacket weather. The sky has submitted its plans."
        )

        res = asyncio.run(
            dispatch_deterministic_controls(
                internal_id=owner,
                user_text="You can stop these",
                platform="telegram",
                start_time=0.0,
                user_manager=UserManager,
                reply_to_text=discoveries_quote,
                recent_assistant_messages=(weather_msg, discoveries_quote),
            )
        )
        assert res is not None
        assert res["model_used"] == "brief_controls"
        assert "discoveries" in res["text"].lower()
        assert "morning weather briefs stay on" in res["text"].lower()

        profile = UserManager.get_user_profile(owner)
        assert profile["ai_scout_enabled"] is False
        assert profile["morning_weather_enabled"] is True
        assert profile["portfolio_briefs_enabled"] is True
        assert profile["weather_updates_disabled"] is False
        assert profile["news_updates_disabled"] is False

    def test_explicit_stop_discoveries_and_keep_weather_exclusion(self):
        from memory.users import UserManager
        from services.proactive_policy import handle_targeted_brief_control

        owner = "owner-brief-2"
        UserManager.update_user_profile(
            owner, {"ai_scout_enabled": True, "morning_weather_enabled": True}
        )

        reply = handle_targeted_brief_control(
            owner, "Can you stop these discoveries, keep the weather please"
        )
        assert reply is not None
        profile = UserManager.get_user_profile(owner)
        assert profile["ai_scout_enabled"] is False
        assert profile["morning_weather_enabled"] is True

        # Resume discoveries naturally
        reply2 = handle_targeted_brief_control(owner, "Resume Curie's discoveries")
        assert reply2 is not None
        assert UserManager.get_user_profile(owner)["ai_scout_enabled"] is True

    def test_reply_to_weather_stops_only_weather_and_keeps_discoveries(self):
        from memory.users import UserManager
        from services.proactive_policy import handle_targeted_brief_control

        owner = "owner-brief-3"
        UserManager.update_user_profile(
            owner, {"ai_scout_enabled": True, "morning_weather_enabled": True}
        )
        reply = handle_targeted_brief_control(
            owner,
            "You can stop these",
            reply_to_text="Bonjour, Hong Kong — 17–21°C; Light jacket weather.",
        )
        assert reply is not None
        profile = UserManager.get_user_profile(owner)
        assert profile["morning_weather_enabled"] is False
        assert profile["ai_scout_enabled"] is True

    def test_unrelated_stop_commands_are_not_hijacked(self):
        from services.proactive_policy import handle_targeted_brief_control

        assert (
            handle_targeted_brief_control("owner-x", "Turn off the bedroom lamp")
            is None
        )
        assert handle_targeted_brief_control("owner-x", "Stop the music please") is None
        assert (
            handle_targeted_brief_control(
                "owner-x",
                "You can stop these",
                reply_to_text="",
                recent_assistant_messages=(),
            )
            is None
        )

    def test_telegram_forwards_text_reply_to_message_into_normalized_input(
        self, monkeypatch
    ):
        from connectors import telegram as tg

        captured: list[dict] = []

        class FakeWorkflow:
            persona = {"name": "Curie"}

            async def process_message(self, payload):
                captured.append(dict(payload))
                return {"text": "Stopped Curie's discoveries."}

        monkeypatch.setattr(tg._runtime, "workflow", FakeWorkflow())

        replies: list[str] = []

        class FakeMessage:
            message_id = 99
            chat_id = 12345
            text = "You can stop these"
            voice = None
            photo = None
            document = None
            from_user = SimpleNamespace(id=777, is_bot=False)
            reply_to_message = SimpleNamespace(
                text="Curie’s discoveries · 1/1\nTech espresso, monsieur.",
                caption=None,
                photo=None,
                document=None,
                from_user=SimpleNamespace(id=1, is_bot=True),
            )

            async def reply_text(self, text, **kwargs):
                replies.append(text)

        update = SimpleNamespace(message=FakeMessage())
        asyncio.run(
            tg._process_and_reply(
                update,
                "You can stop these",
                "owner-tg-reply",
                reply_to_text="Curie’s discoveries · 1/1\nTech espresso, monsieur.",
                reply_to_from_bot=True,
            )
        )
        assert captured
        assert "Curie’s discoveries" in captured[0]["reply_to_text"]
        assert captured[0]["reply_to_from_bot"] is True


# ── 3: Self-Enhancement Surgical Remediation & Clean Alerting ──────────────


class TestSelfEnhancementSurgicalRemediation:
    def _init_git_repo(self, tmp_path: Path, files: dict[str, str]) -> Path:
        repo = tmp_path / "repo"
        repo.mkdir()
        for rel, content in files.items():
            full = repo / rel
            full.parent.mkdir(parents=True, exist_ok=True)
            full.write_text(content, encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(
            ["git", "config", "user.email", "test@local"], cwd=repo, check=True
        )
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
        return repo

    def test_deterministic_f401_fixer_handles_large_500_line_file_with_2_line_diff(
        self, tmp_path
    ):
        from services.action_previews import ActionPreviewStore
        from services.self_enhancement import SelfEnhancementService

        # 500-line file with a single unused import (exact scenario that broke before!)
        filler = "\n".join(f"VAL_{i} = {i}" for i in range(500))
        content = (
            "from typing import Any, Sequence\n\n"
            f"{filler}\n\n"
            "def take_seq(xs: Sequence[str]) -> int:\n"
            "    return len(xs)\n"
        )
        repo = self._init_git_repo(tmp_path, {"agent/big_module.py": content})
        svc = SelfEnhancementService(
            repo_root=repo,
            state_root=tmp_path / "state",
            previews=ActionPreviewStore(tmp_path / "previews"),
            python_executable=Path(sys.executable),
            enable_regression_lane=False,
        )

        finding = {
            "id": "f401-big",
            "source": "flake8",
            "rule": "F401",
            "title": "F401 in agent/big_module.py:1",
            "target_files": ["agent/big_module.py"],
            "line_number": 1,
            "evidence": "agent/big_module.py:1:1: F401 'typing.Any' imported but unused",
        }
        proposal = svc._propose(
            "owner-se", "Remove unused import Any", repo, finding=finding
        )
        assert len(proposal["files"]) == 1
        after = proposal["files"][0]["after"]
        assert "from typing import Sequence" in after
        assert "Any" not in after
        assert "VAL_499 = 499" in after  # Entire 500-line file preserved verbatim!

    def test_surgical_llm_edit_fixes_950_line_file_without_exceeding_line_limit(
        self, tmp_path, monkeypatch
    ):
        from services.action_previews import ActionPreviewStore
        from services.self_enhancement import SelfEnhancementService

        filler_top = "\n".join(f"CONST_{i} = {i}" for i in range(400))
        filler_bot = "\n".join(f"TAIL_{i} = {i}" for i in range(520))
        content = (
            "import requests\n\n"
            f"{filler_top}\n"
            "def fetch_status(url: str) -> int:\n"
            "    resp = requests.get(url)\n"
            "    return resp.status_code\n"
            f"{filler_bot}\n"
        )
        repo = self._init_git_repo(tmp_path, {"services/fetcher.py": content})
        svc = SelfEnhancementService(
            repo_root=repo,
            state_root=tmp_path / "state",
            previews=ActionPreviewStore(tmp_path / "previews"),
            python_executable=Path(sys.executable),
            enable_regression_lane=False,
        )

        # Mock coding LLM returning ONLY a localized surgical JSON edit (not whole file!)
        import llm.manager as llm_manager

        def fake_ask(prompt, **kwargs):
            # Verify prompt sent a focused excerpt, NOT all 930 lines
            assert "lines omitted" in str(prompt)
            return json.dumps(
                {
                    "summary": "Add explicit timeout to requests.get in fetch_status",
                    "edits": [
                        {
                            "path": "services/fetcher.py",
                            "target": "def fetch_status(url: str) -> int:\n    resp = requests.get(url)\n    return resp.status_code",
                            "replacement": "def fetch_status(url: str) -> int:\n    resp = requests.get(url, timeout=15)\n    return resp.status_code",
                        }
                    ],
                }
            )

        monkeypatch.setattr(llm_manager, "ask_llm", fake_ask)

        finding = {
            "id": "b113-big",
            "source": "bandit",
            "rule": "B113",
            "title": "B113 in services/fetcher.py:404",
            "target_files": ["services/fetcher.py"],
            "line_number": 404,
            "evidence": "Call to requests without timeout",
        }
        proposal = svc._propose(
            "owner-se-2", "Add timeout to requests.get", repo, finding=finding
        )
        after = proposal["files"][0]["after"]
        assert "requests.get(url, timeout=15)" in after
        assert "CONST_0 = 0" in after and "TAIL_519 = 519" in after

    def test_medium_failed_attempt_is_not_marked_actionable_for_telegram_spam(
        self, tmp_path
    ):
        from services.action_previews import ActionPreviewStore
        from services.self_enhancement import SelfEnhancementService

        # Medium bandit B113 finding whose injected proposer fails intentionally
        repo = self._init_git_repo(
            tmp_path,
            {
                "services/net.py": (
                    "import requests\n\n"
                    "def ping(url: str):\n"
                    "    return requests.get(url)\n"
                )
            },
        )

        def broken_proposer(_req, _wt):
            raise ValueError("Simulated proposer failure")

        svc = SelfEnhancementService(
            repo_root=repo,
            state_root=tmp_path / "state",
            previews=ActionPreviewStore(tmp_path / "previews"),
            proposer=broken_proposer,
            python_executable=Path(sys.executable),
            enable_regression_lane=False,
        )
        report = svc.run_cycle("owner-se-3", {"self_enhancement_auto_prepare": True})
        assert report["status"] == "findings_tracked"
        assert report["actionable"] is False
        assert "ValueError:" not in report["summary"]

    def test_end_to_end_run_cycle_prepares_verified_patch_for_500_line_f401(
        self, tmp_path
    ):
        from services.action_previews import ActionPreviewStore
        from services.self_enhancement import SelfEnhancementService

        filler = "\n".join(f"ITEM_{i} = {i}" for i in range(500))
        content = (
            "from typing import Any, Sequence\n\n"
            f"{filler}\n\n"
            "def count_items(values: Sequence[int]) -> int:\n"
            "    return len(values)\n"
        )
        repo = self._init_git_repo(tmp_path, {"agent/big_unused.py": content})
        svc = SelfEnhancementService(
            repo_root=repo,
            state_root=tmp_path / "state",
            previews=ActionPreviewStore(tmp_path / "previews"),
            python_executable=Path(sys.executable),
            enable_regression_lane=False,
        )
        report = svc.run_cycle("owner-se-4", {"self_enhancement_auto_prepare": True})
        assert report["status"] == "patch_ready"
        assert report["actionable"] is True
        assert report.get("preview_id")
        # Diff should be a tiny surgical 1-line import fix, never 500 lines
        preview = svc.previews.load("owner-se-4", report["preview_id"])
        assert preview is not None
        assert len(preview["payload"]["files"]) == 1
        diff_text = str(preview["payload"]["diff"] or "")
        changed_lines = [
            ln
            for ln in diff_text.splitlines()
            if (ln.startswith("+") or ln.startswith("-"))
            and not ln.startswith("+++")
            and not ln.startswith("---")
        ]
        assert len(changed_lines) <= 4
        assert "from typing import Sequence" in preview["payload"]["files"][0]["after"]
        assert "ITEM_499 = 499" in preview["payload"]["files"][0]["after"]

    def test_proactive_messaging_drops_stale_commit_enhancement_report(
        self, tmp_path, monkeypatch
    ):
        from memory.users import UserManager
        from services.proactive_messaging import ProactiveMessagingService
        import services.self_enhancement as se_mod

        owner = "owner-se-stale"
        UserManager.update_user_profile(
            owner,
            {
                "proactive_messaging_enabled": True,
                "proactive_quiet_hours": {"start": 0, "end": 0},
                "self_enhancement_pending_report_id": "se-stale-001",
            },
        )
        stale_report = {
            "id": "se-stale-001",
            "status": "findings_tracked",
            "base_sha": "deadbeef00000000000000000000000000000000",
            "by_severity": {"high": 1},
            "actionable": True,
            "summary": "Old commit finding",
        }
        monkeypatch.setattr(
            se_mod,
            "get_run_report",
            lambda _oid, rid: stale_report if rid == "se-stale-001" else None,
        )

        svc = ProactiveMessagingService(
            workflow=SimpleNamespace(), connectors={"telegram": object()}
        )
        svc.message_probability = 1.0
        svc._self_enhancement = SimpleNamespace(
            _git=lambda *_a, **_kw: {
                "returncode": 0,
                "output": "1111111111111111111111111111111111111111\n",
            }
        )

        async def _no_gen(*_a, **_kw):
            return ""

        sent = []

        async def _capture_send(*a, **kw):
            sent.append((a, kw))
            return True

        monkeypatch.setattr(svc, "_generate_proactive_message", _no_gen)
        monkeypatch.setattr(svc, "_send_via_connector", _capture_send)
        asyncio.run(
            svc._maybe_send_proactive_message(
                {
                    "internal_id": owner,
                    "platform": "telegram",
                    "external_user_id": "12345",
                    "proactive_interval_hours": 24,
                    "timezone": "UTC",
                }
            )
        )
        assert sent == []
        prof = UserManager.get_user_profile(owner) or {}
        assert prof.get("self_enhancement_pending_report_id") == ""
