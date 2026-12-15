"""Tests for Curie's continuous self-enhancement, weakness & vulnerability remediation."""

from __future__ import annotations

import asyncio
from difflib import unified_diff
import hashlib
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest

from agent.tooling import get_runtime_registry
from memory import UserManager, local_store
from services.action_previews import ActionPreviewStore
from services.self_enhancement import (
    SelfEnhancementService,
    _safe_relative_path,
    dismiss_finding,
    get_run_report,
    handle_self_enhancement_command,
    list_findings,
    render_backlog,
    render_enhancement_digest,
    render_enhancement_report,
)
from utils.circuit_breaker import get_circuit_breaker


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _make_repo(
    tmp_path: Path,
    *,
    vulnerable: bool = False,
    static_bug: bool = False,
    failing_test: bool = False,
) -> Path:
    root = tmp_path / "repo"
    (root / "services").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)
    if vulnerable:
        code = (
            "import subprocess\n\n"
            "def run_check(cmd: str) -> int:\n"
            "    return subprocess.run(cmd, shell=True, check=False).returncode\n"
        )
    elif static_bug:
        code = (
            "def run_check() -> int:\n"
            "    try:\n"
            "        return 1\n"
            "    except:\n"
            "        return 0\n"
        )
    else:
        code = (
            "def run_check() -> int:\n" "    return 0\n"
            if failing_test
            else "def run_check() -> int:\n    return 1\n"
        )
    (root / "services" / "worker.py").write_text(code, encoding="utf-8")
    test_body = (
        "from services.worker import run_check\n\n"
        "def test_worker():\n"
        "    assert callable(run_check)\n"
        if vulnerable
        else "from services.worker import run_check\n\n"
        "def test_worker():\n"
        "    assert run_check() == 1\n"
    )
    (root / "tests" / "test_worker.py").write_text(test_body, encoding="utf-8")
    _git(root, "init")
    _git(root, "config", "user.email", "curie-tests@example.invalid")
    _git(root, "config", "user.name", "Curie Tests")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "initial")
    return root


def _make_proposal(worktree: Path, rel_path: str, after: str, summary: str) -> dict:
    path = worktree / rel_path
    before = path.read_text(encoding="utf-8")
    diff = "\n".join(
        unified_diff(
            before.splitlines(),
            after.splitlines(),
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
            lineterm="",
        )
    )
    return {
        "root": str(worktree),
        "request": summary,
        "summary": summary,
        "files": [
            {
                "path": rel_path,
                "existed": True,
                "before": before,
                "after": after,
                "before_hash": hashlib.sha256(before.encode("utf-8")).hexdigest(),
            }
        ],
        "diff": f"```diff\n{diff}\n```",
    }


def _service(
    tmp_path: Path,
    root: Path,
    *,
    proposer=None,
    enable_regression_lane: bool = True,
) -> SelfEnhancementService:
    return SelfEnhancementService(
        root,
        state_root=tmp_path / "enhance-state",
        previews=ActionPreviewStore(tmp_path / "enhance-previews"),
        proposer=proposer,
        python_executable=Path(sys.executable),
        scan_roots=("services",),
        enable_regression_lane=enable_regression_lane,
    )


class TestSelfEnhancementDiscoveryAndRemediation:
    def test_discovers_bandit_vulnerability_and_prepares_verified_fix(self, tmp_path):
        root = _make_repo(tmp_path, vulnerable=True)
        fixed_code = (
            "import subprocess\n\n"
            "def run_check(cmd: list[str]) -> int:\n"
            "    return subprocess.run(cmd, shell=False, check=False).returncode\n"
        )
        svc = _service(
            tmp_path,
            root,
            proposer=lambda _req, wt: _make_proposal(
                wt,
                "services/worker.py",
                fixed_code,
                "Replace shell=True subprocess call with shell=False",
            ),
        )

        report = svc.run_cycle("owner", {"self_enhancement_auto_prepare": True})

        assert report["status"] == "patch_ready"
        assert report["actionable"] is True
        assert report["preview_id"]
        assert report["by_category"].get("vulnerability", 0) >= 1
        # Live checkout MUST remain untouched until explicit owner approval
        assert "shell=True" in (root / "services" / "worker.py").read_text(
            encoding="utf-8"
        )
        assert not list((tmp_path / "enhance-state" / "worktrees").iterdir())
        preview = svc.previews.load(
            "owner", report["preview_id"], expected_action="project_change"
        )
        assert "shell=False" in preview["payload"]["files"][0]["after"]
        assert "Nothing has been applied" in render_enhancement_digest(report)
        assert "Self-Enhancement Report" in render_enhancement_report(report)

    def test_rejects_incomplete_fix_that_leaves_vulnerability_open(self, tmp_path):
        root = _make_repo(tmp_path, vulnerable=True)
        still_vuln = (
            "import subprocess\n\n"
            "def run_check(cmd: str) -> int:\n"
            "    # comment only\n"
            "    return subprocess.run(cmd, shell=True, check=False).returncode\n"
        )
        svc = _service(
            tmp_path,
            root,
            proposer=lambda _req, wt: _make_proposal(
                wt, "services/worker.py", still_vuln, "No-op comment"
            ),
        )

        report = svc.run_cycle("owner", {"self_enhancement_auto_prepare": True})

        assert report["status"] == "findings_tracked"
        assert report["preview_id"] == ""
        findings = list_findings("owner")
        assert findings and findings[0]["attempt_count"] == 1
        assert "still present" in findings[0]["last_note"].lower()

    def test_blocks_secret_introduction_and_governance_edits(self, tmp_path):
        for forbidden in (
            "services/self_enhancement.py",
            "services/bounded_autonomy.py",
            "services/credential_vault.py",
            "scripts/vault_exec.py",
            "tests/test_architecture_boundaries.py",
            ".env",
        ):
            with pytest.raises(PermissionError):
                _safe_relative_path(forbidden)

        root = _make_repo(tmp_path, static_bug=True)
        leaked = (
            'TOKEN = "sk-' + "proj-" + 'FakeLeakedSecretValue1234567890"\n'
            "def run_check() -> int:\n"
            "    return 1\n"
        )
        svc = _service(
            tmp_path,
            root,
            proposer=lambda _req, wt: _make_proposal(
                wt, "services/worker.py", leaked, "Bad patch with secret"
            ),
        )
        report = svc.run_cycle("owner", {"self_enhancement_auto_prepare": True})
        assert report["preview_id"] == ""
        assert "secret-like token" in list_findings("owner")[0]["last_note"].lower()

    def test_discovers_static_bug_and_auto_resolves_when_fixed(self, tmp_path):
        root = _make_repo(tmp_path, static_bug=True)
        svc = _service(tmp_path, root)

        r1 = svc.run_cycle("owner", {"self_enhancement_auto_prepare": False})
        assert r1["status"] == "findings_tracked"
        assert r1["new_findings"] >= 1
        active = list_findings("owner")
        assert any(f["rule"] == "E722" for f in active)

        # Fix the bare except in repo, commit, and re-scan -> auto-resolved!
        (root / "services" / "worker.py").write_text(
            "def run_check() -> int:\n    return 1\n", encoding="utf-8"
        )
        _git(root, "add", "services/worker.py")
        _git(root, "commit", "-m", "fix bare except")

        r2 = svc.run_cycle("owner", {"self_enhancement_auto_prepare": False})
        assert r2["status"] == "healthy"
        assert r2["resolved_findings"] >= 1
        assert list_findings("owner") == []

    def test_mines_runtime_weaknesses_and_open_circuit_breakers(self, tmp_path):
        root = _make_repo(tmp_path, vulnerable=False)
        for i in range(4):
            local_store.save_learning_event(
                {
                    "id": f"ev-{i}",
                    "owner_id": "owner",
                    "source": "tool_verification_mismatch",
                    "created_at": "2026-12-15T00:00:00+00:00",
                }
            )
        brk = get_circuit_breaker("fx:broken.example", failure_threshold=2)
        brk.record_failure("http_500")
        brk.record_failure("http_500")

        svc = _service(tmp_path, root, enable_regression_lane=False)
        report = svc.run_cycle("owner", {"self_enhancement_auto_prepare": False})

        assert report["status"] == "findings_tracked"
        findings = list_findings("owner")
        rules = {f["rule"] for f in findings}
        assert "tool_verification_mismatch" in rules
        assert "BREAKER_OPEN" in rules
        assert "Self-Enhancement Backlog" in render_backlog(findings)

    def test_detects_rotating_regression_failure_and_repairs_it(self, tmp_path):
        root = _make_repo(tmp_path, failing_test=True)
        svc = _service(
            tmp_path,
            root,
            proposer=lambda _req, wt: _make_proposal(
                wt,
                "services/worker.py",
                "def run_check() -> int:\n    return 1\n",
                "Fix run_check return value",
            ),
        )
        report = svc.run_cycle("owner", {"self_enhancement_auto_prepare": True})
        assert report["status"] == "patch_ready"
        assert report["regression_lane"]["passed"] is False
        assert report["preview_id"]


class TestSelfEnhancementControlsAndGovernance:
    def test_owner_only_enhance_commands_and_registry(self, monkeypatch):
        monkeypatch.setenv("MASTER_USER_ID", "owner")
        cap = get_runtime_registry().get("self_enhancement")
        assert cap.name == "self_enhancement"

        denied = asyncio.run(
            handle_self_enhancement_command("stranger", "/enhance on", {})
        )
        assert "configured owner" in denied

        on_msg = asyncio.run(
            handle_self_enhancement_command("owner", "/enhance on", {})
        )
        assert "ON" in on_msg
        assert UserManager.get_user_profile("owner")["self_enhancement_enabled"] is True

        iv_msg = asyncio.run(
            handle_self_enhancement_command("owner", "/enhance interval 2", {})
        )
        assert "2 hour" in iv_msg
        assert (
            UserManager.get_user_profile("owner")["self_enhancement_interval_hours"]
            == 2.0
        )

        status_msg = asyncio.run(
            handle_self_enhancement_command("owner", "/enhance status", {})
        )
        assert "Continuous Self-Enhancement" in status_msg
        assert "On" in status_msg

        off_msg = asyncio.run(
            handle_self_enhancement_command("owner", "/enhance off", {})
        )
        assert "OFF" in off_msg
        assert (
            UserManager.get_user_profile("owner")["self_enhancement_enabled"] is False
        )

    def test_dismiss_finding_persists_across_rescans(self, tmp_path):
        root = _make_repo(tmp_path, static_bug=True)
        svc = _service(tmp_path, root, enable_regression_lane=False)

        svc.run_cycle("owner", {"self_enhancement_auto_prepare": False})
        items = list_findings("owner")
        assert len(items) == 1
        fid = items[0]["id"]
        assert dismiss_finding("owner", fid) is not None
        assert list_findings("owner") == []

        # Re-scan must respect owner's dismissal and not re-open it
        svc.run_cycle("owner", {"self_enhancement_auto_prepare": False})
        assert list_findings("owner") == []

    def test_run_due_respects_host_pressure_and_interval(self, tmp_path):
        root = _make_repo(tmp_path)
        svc = _service(tmp_path, root, enable_regression_lane=False)
        with patch(
            "services.self_enhancement._background_capacity_available",
            return_value=False,
        ):
            assert svc.run_due("owner", {"self_enhancement_enabled": True}) is None

        with patch(
            "services.self_enhancement._background_capacity_available",
            return_value=True,
        ):
            r1 = svc.run_due("owner", {"self_enhancement_enabled": True})
            assert r1 is not None and r1["status"] == "healthy"
            assert get_run_report("owner", r1["id"]) is not None
            # Immediately due again -> skipped by interval
            prof = UserManager.get_user_profile("owner")
            prof["self_enhancement_enabled"] = True
            assert svc.run_due("owner", prof) is None
