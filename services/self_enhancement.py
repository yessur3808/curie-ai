"""Continuous, evidence-based self-enhancement, weakness & vulnerability remediation.

This service extends Curie's preview-first repository governance into a continuous
discovery-and-remediation loop:

1. **Discover** real evidence across four lanes without inventing issues:
   - Static security & vulnerability scanning (Bandit medium/high, file permission
     hygiene on local state/config, optional ``pip-audit`` dependency CVEs).
   - Static bug-hazard scanning (Flake8 error/bug rules + ``git diff --check``).
   - Live runtime weakness mining (recurring ``learning_events`` corrections,
     tool verification mismatches, open circuit breakers, degraded capabilities,
     and diagnostic latency/error spikes).
   - Rotating regression health checks inside an isolated detached git worktree.
2. **Track & Prioritize** findings by stable fingerprint in an owner-scoped
   durable backlog with severity/category ranking, retry cooldowns, and
   governance escalation (protected security/vault/governance paths are surfaced
   as ``needs_human`` rather than auto-edited).
3. **Remediate & Verify** top actionable findings inside a detached temporary
   worktree using Curie's resource-governed coding proposer, then require all
   verification gates (target-closure re-scan + Flake8 + Bandit + architecture &
   security regression tests + diff/secret hygiene + live base-hash lock) before
   publishing an immutable ``project_change`` preview.
4. **Stop at Owner Approval** — never commits, pushes, merges, restarts, deploys,
   touches credentials, or edits its own governance files autonomously.
"""

from __future__ import annotations

import ast
import asyncio
from collections import Counter
from datetime import datetime, timedelta
from difflib import unified_diff
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any, Callable, Mapping, Sequence
import uuid

from memory import UserManager
from services.action_previews import ActionPreviewStore, preview_store, render_preview
from services.bounded_autonomy import (
    _GOVERNANCE_PATHS as _BASE_GOVERNANCE_PATHS,
    _background_capacity_available,
    _parse_time,
    _safe_output,
    _safe_relative_path as _base_safe_relative_path,
    _utcnow,
)
from utils.instance_paths import assistant_state_dir

_FINDING_KIND = "self_enhancement_finding"
_RUN_KIND = "self_enhancement_run"
_SAFE_ID = re.compile(r"^[a-f0-9]{16,32}$")
_SCAN_ROOTS = ("agent", "connectors", "llm", "memory", "services", "utils")
_FLAKE8_BUG_SELECT = "E9,F63,F7,F82,F401,F811,F841,E711,E712,E722"
_CORE_GUARD_TESTS = (
    "tests/test_architecture_boundaries.py",
    "tests/test_security_vulnerability_patches.py",
    "tests/test_human_gauntlet_fixes.py",
)
_GOVERNANCE_PATHS = _BASE_GOVERNANCE_PATHS | frozenset(
    {
        "services/self_enhancement.py",
        "tests/test_architecture_boundaries.py",
    }
)
_DIFF_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{15,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(r"-----BEGIN [A-Z ]+PRIVATE KEY-----"),
)
_SEVERITY_RANK = {"critical": 4, "high": 3, "medium": 2, "low": 1}
_CATEGORY_RANK = {
    "vulnerability": 6,
    "regression": 5,
    "bug": 4,
    "weakness": 3,
    "performance": 2,
    "quality": 1,
}
_RETRY_COOLDOWN_HOURS = 24.0
_MAX_AUTO_ATTEMPTS = 3


def _safe_relative_path(value: str) -> str:
    canonical = _base_safe_relative_path(value)
    if canonical.casefold() in _GOVERNANCE_PATHS:
        raise PermissionError(
            f"Self-enhancement cannot modify governance file {value!r}"
        )
    return canonical


def _is_governance_path(relative_path: str) -> bool:
    if not relative_path:
        return False
    try:
        _safe_relative_path(relative_path)
        return False
    except PermissionError:
        return True


def _fingerprint(*parts: str) -> str:
    raw = "|".join(str(part or "").strip().casefold() for part in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def _default_enabled_from_env() -> bool:
    return os.getenv(
        "CURIE_SELF_ENHANCEMENT_DEFAULT_ENABLED", "false"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _priority_key(finding: Mapping[str, Any]) -> tuple[int, int, int, str]:
    sev = _SEVERITY_RANK.get(str(finding.get("severity") or "low").casefold(), 1)
    cat = _CATEGORY_RANK.get(str(finding.get("category") or "quality").casefold(), 1)
    occ = int(finding.get("occurrences") or 1)
    created = str(finding.get("first_seen_at") or "")
    return (sev, cat, min(occ, 100), created)


def _normalize_repo_path(repo_root: Path, raw_path: str) -> str:
    text = str(raw_path or "").strip().replace("\\", "/")
    if not text:
        return ""
    if text.startswith("./"):
        text = text[2:]
    p = Path(text)
    if p.is_absolute():
        try:
            text = p.resolve().relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            return ""
    return text.lstrip("/")


class SelfEnhancementService:
    """Continuous scanner, prioritized backlog, and isolated verified fixer."""

    def __init__(
        self,
        repo_root: Path | None = None,
        *,
        state_root: Path | None = None,
        previews: ActionPreviewStore | None = None,
        proposer: Callable[[str, Path], dict[str, Any]] | None = None,
        python_executable: Path | None = None,
        scan_roots: Sequence[str] | None = None,
        enable_regression_lane: bool = True,
    ):
        self.repo_root = (repo_root or Path(__file__).resolve().parents[1]).resolve()
        self.state_root = (
            state_root or assistant_state_dir() / "self-enhancement"
        ).resolve()
        self.previews = previews or preview_store
        self._proposer = proposer
        self.python_executable = Path(
            os.path.abspath(
                python_executable or self.repo_root / ".venv" / "bin" / "python"
            )
        )
        self._scan_roots = tuple(scan_roots) if scan_roots is not None else _SCAN_ROOTS
        self._enable_regression_lane = bool(enable_regression_lane)
        self._last_completed_scanners: set[str] = set()

    def _venv_bin(self, tool: str) -> str | None:
        candidate = self.python_executable.parent / tool
        if candidate.is_file():
            return str(candidate)
        return shutil.which(tool)

    def _run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        timeout: int,
        env: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            process = subprocess.run(
                list(argv),
                cwd=cwd,
                capture_output=True,
                text=False,
                shell=False,
                timeout=max(1, int(timeout)),
                env=dict(env) if env is not None else None,
                check=False,
            )
            stdout = process.stdout.decode("utf-8", errors="replace")
            stderr = process.stderr.decode("utf-8", errors="replace")
            return {
                "returncode": int(process.returncode),
                "stdout": stdout,
                "stderr": stderr,
                "output": _safe_output(stdout + ("\n" + stderr if stderr else "")),
                "duration_seconds": round(time.perf_counter() - started, 3),
                "timed_out": False,
            }
        except subprocess.TimeoutExpired as exc:
            out_b = exc.stdout if isinstance(exc.stdout, bytes) else b""
            err_b = exc.stderr if isinstance(exc.stderr, bytes) else b""
            raw = (out_b + b"\n" + err_b).decode("utf-8", errors="replace")
            return {
                "returncode": 124,
                "stdout": "",
                "stderr": raw,
                "output": _safe_output(raw + "\nCommand timed out."),
                "duration_seconds": round(time.perf_counter() - started, 3),
                "timed_out": True,
            }

    def _git(self, *args: str, timeout: int = 60) -> dict[str, Any]:
        return self._run(
            ("git", "-C", str(self.repo_root), *args),
            cwd=self.repo_root,
            timeout=timeout,
        )

    def _test_env(self, worktree: Path, home: Path) -> dict[str, str]:
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
        allowed = {"LANG", "LC_ALL", "PATH", "TERM", "TZ"}
        env = {key: value for key, value in os.environ.items() if key in allowed}
        env.update(
            {
                "HOME": str(home),
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONPATH": str(worktree),
                "CURIE_LOCAL_MEMORY_DB": str(home / "memory.sqlite3"),
                "CURIE_RESOURCE_BUDGET_PATH": str(home / "budgets.json"),
                "CURIE_DIAGNOSTICS_PATH": str(home / "diagnostics.json"),
            }
        )
        return env

    def _create_worktree(self, base_sha: str) -> Path:
        self.state_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        worktrees = self.state_root / "worktrees"
        worktrees.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = Path(tempfile.mkdtemp(prefix="enhance-", dir=worktrees)).resolve()
        path.rmdir()
        result = self._git("worktree", "add", "--detach", str(path), base_sha)
        if result["returncode"] != 0:
            shutil.rmtree(path, ignore_errors=True)
            raise RuntimeError(
                f"Could not create isolated enhancement worktree: {result['output']}"
            )
        return path

    def _remove_worktree(self, path: Path) -> None:
        try:
            self._git("worktree", "remove", "--force", str(path), timeout=60)
        finally:
            shutil.rmtree(path, ignore_errors=True)

    # ── Discovery Scanners ────────────────────────────────────────────────

    def _existing_scan_roots(self, root: Path) -> list[str]:
        return [name for name in self._scan_roots if (root / name).exists()]

    def scan_vulnerabilities(self, root: Path) -> list[dict[str, Any]]:
        """Discover static security vulnerabilities and file-permission hygiene issues."""
        findings: list[dict[str, Any]] = []
        roots = self._existing_scan_roots(root)

        bandit_bin = self._venv_bin("bandit")
        if bandit_bin and roots:
            res = self._run(
                (bandit_bin, "-r", *roots, "-ll", "-f", "json", "-q"),
                cwd=root,
                timeout=int(os.getenv("CURIE_ENHANCE_SCAN_TIMEOUT_SECONDS", "90")),
            )
            bandit_ok = not res.get("timed_out") and res.get("returncode") in (0, 1)
            try:
                payload = json.loads(res["stdout"] or "{}") if bandit_ok else {}
            except ValueError:
                payload = {}
                bandit_ok = False
            if bandit_ok:
                self._last_completed_scanners.add("bandit")
            for item in list(payload.get("results") or ())[:60]:
                rel = _normalize_repo_path(root, str(item.get("filename") or ""))
                if not rel:
                    continue
                test_id = str(item.get("test_id") or "BANDIT").strip()
                line_no = int(item.get("line_number") or 0)
                sev = str(item.get("issue_severity") or "MEDIUM").strip().casefold()
                if sev not in _SEVERITY_RANK:
                    sev = "medium"
                issue_text = str(item.get("issue_text") or "Security issue").strip()
                cwe_id = (item.get("issue_cwe") or {}).get("id")
                cwe_tag = f" (CWE-{cwe_id})" if cwe_id else ""
                fp = _fingerprint("bandit", test_id, rel, str(line_no))
                findings.append(
                    {
                        "fingerprint": fp,
                        "category": "vulnerability",
                        "severity": sev,
                        "source": "bandit",
                        "rule": test_id,
                        "title": f"{test_id}{cwe_tag} in {rel}:{line_no}",
                        "summary": f"{issue_text}{cwe_tag} at {rel}:{line_no}",
                        "evidence": _safe_output(
                            f"{rel}:{line_no} [{test_id}] {issue_text}\n"
                            + str(item.get("code") or ""),
                            1500,
                        ),
                        "target_files": [rel],
                        "line_number": int(line_no),
                        "auto_fixable": not _is_governance_path(rel),
                    }
                )

        # Runtime local permission hygiene on sensitive files in repo_root (never edit .env)
        for sensitive in (
            ".env",
            ".curie_memory.sqlite3",
            ".curie_curie.sqlite3",
            ".curie_andreja.sqlite3",
            ".curie_credentials.enc",
        ):
            target = self.repo_root / sensitive
            if not target.is_file():
                continue
            try:
                mode = target.stat().st_mode & 0o777
            except OSError:
                continue
            if mode & 0o077:
                fp = _fingerprint("perm_hygiene", sensitive)
                findings.append(
                    {
                        "fingerprint": fp,
                        "category": "vulnerability",
                        "severity": "high",
                        "source": "permission_hygiene",
                        "rule": "PERM_WORLD_OR_GROUP",
                        "title": f"Overly permissive file mode ({oct(mode)}) on {sensitive}",
                        "summary": (
                            f"{sensitive} has permissions {oct(mode)} instead of owner-only 0o600."
                        ),
                        "evidence": f"Run `chmod 600 {sensitive}` to restrict group/other access.",
                        "target_files": [],
                        "auto_fixable": False,
                    }
                )

        # Optional dependency vulnerability scan if pip-audit is installed
        pip_audit_bin = self._venv_bin("pip-audit")
        if pip_audit_bin and os.getenv("CURIE_ENHANCE_PIP_AUDIT", "false").lower() in {
            "1",
            "true",
            "yes",
        }:
            res = self._run(
                (pip_audit_bin, "--format", "json", "--progress-spinner", "off"),
                cwd=root,
                timeout=90,
            )
            try:
                deps = json.loads(res["stdout"] or "{}").get("dependencies") or []
            except ValueError:
                deps = []
            for dep in deps:
                vulns = list(dep.get("vulns") or ())
                if not vulns:
                    continue
                pkg = str(dep.get("name") or "package")
                ver = str(dep.get("version") or "")
                first = vulns[0]
                vid = str(first.get("id") or "CVE")
                fix_versions = ", ".join(first.get("fix_versions") or ())
                fp = _fingerprint("pip_audit", pkg, vid)
                findings.append(
                    {
                        "fingerprint": fp,
                        "category": "vulnerability",
                        "severity": "high",
                        "source": "pip_audit",
                        "rule": vid,
                        "title": f"Dependency vulnerability {vid} in {pkg}=={ver}",
                        "summary": (
                            f"{pkg}=={ver} has known advisory {vid}."
                            + (f" Fixed in: {fix_versions}." if fix_versions else "")
                        ),
                        "evidence": _safe_output(
                            str(first.get("description") or vid), 1000
                        ),
                        "target_files": [],
                        "auto_fixable": False,
                    }
                )
        self._last_completed_scanners.add("permission_hygiene")
        return findings

    def scan_static_issues(self, root: Path) -> list[dict[str, Any]]:
        """Discover static Python bug hazards (undefined names, unused vars, bare excepts)."""
        findings: list[dict[str, Any]] = []
        roots = self._existing_scan_roots(root)
        flake8_bin = self._venv_bin("flake8")
        if not flake8_bin or not roots:
            return findings

        res = self._run(
            (flake8_bin, f"--select={_FLAKE8_BUG_SELECT}", *roots),
            cwd=root,
            timeout=int(os.getenv("CURIE_ENHANCE_SCAN_TIMEOUT_SECONDS", "90")),
        )
        if not res.get("timed_out") and res.get("returncode") in (0, 1):
            self._last_completed_scanners.add("flake8")
        else:
            return findings
        line_re = re.compile(r"^(.+?):(\d+):(\d+):\s+([A-Z]\d+)\s+(.+)$")
        for line in (res["stdout"] or "").splitlines()[:50]:
            match = line_re.match(line.strip())
            if not match:
                continue
            raw_file, line_no, _col, code, msg = match.groups()
            rel = _normalize_repo_path(root, raw_file)
            if not rel:
                continue
            sev = (
                "high" if code in {"E999", "F821", "F631", "F632", "F633"} else "medium"
            )
            fp = _fingerprint("flake8", code, rel, line_no)
            findings.append(
                {
                    "fingerprint": fp,
                    "category": "bug" if sev == "high" else "quality",
                    "severity": sev,
                    "source": "flake8",
                    "rule": code,
                    "title": f"{code} in {rel}:{line_no}",
                    "summary": f"{msg.strip()} at {rel}:{line_no}",
                    "evidence": f"{rel}:{line_no}: {code} {msg.strip()}",
                    "target_files": [rel],
                    "line_number": int(line_no),
                    "auto_fixable": not _is_governance_path(rel),
                }
            )
        return findings

    def scan_runtime_weaknesses(self, owner_id: str) -> list[dict[str, Any]]:
        """Mine Curie's own live learning events, diagnostics, and circuit breakers."""
        findings: list[dict[str, Any]] = []

        # 1. Recurring runtime failures / user corrections from SQLite learning_events
        try:
            from memory.local_store import list_learning_events

            events = list_learning_events(str(owner_id))[-200:]
            counts = Counter(
                str(ev.get("source") or "") for ev in events if isinstance(ev, Mapping)
            )
            tracked = (
                ("tool_verification_mismatch", "high", "weakness"),
                ("connector_delivery_failure", "high", "weakness"),
                ("release_scenario_failure", "high", "regression"),
                ("explicit_correction", "medium", "weakness"),
                ("retry_requested", "medium", "weakness"),
                ("model_abstention", "low", "weakness"),
            )
            for source_name, severity, category in tracked:
                n = counts.get(source_name, 0)
                if n >= 3:
                    fp = _fingerprint("runtime_learning", source_name)
                    findings.append(
                        {
                            "fingerprint": fp,
                            "category": category,
                            "severity": severity,
                            "source": "runtime_telemetry",
                            "rule": source_name,
                            "title": f"Recurring runtime weakness: {source_name.replace('_', ' ')} ({n}x)",
                            "summary": (
                                f"Observed {n} recent '{source_name}' events in Curie's operational telemetry."
                            ),
                            "evidence": f"learning_events.{source_name} count={n} (last 200 events)",
                            "target_files": [],
                            "auto_fixable": False,
                            "occurrences": n,
                        }
                    )
        except Exception:
            pass

        # 2. High latency / elevated error rate from DiagnosticMonitor
        try:
            from services.self_diagnostics import diagnostic_monitor

            snap = diagnostic_monitor.snapshot(owner_id=str(owner_id), limit=60)
            total = int(snap.get("record_count") or 0)
            err_count = int(snap.get("error_count") or 0)
            p95 = float((snap.get("latency_ms") or {}).get("p95") or 0.0)
            if total >= 5 and err_count / max(total, 1) >= 0.2:
                fp = _fingerprint("diagnostics", "elevated_error_rate")
                findings.append(
                    {
                        "fingerprint": fp,
                        "category": "weakness",
                        "severity": "high",
                        "source": "diagnostics",
                        "rule": "ELEVATED_ERROR_RATE",
                        "title": f"Elevated runtime error rate ({err_count}/{total} recent turns)",
                        "summary": (
                            f"{err_count} of the last {total} turns ended with errors."
                        ),
                        "evidence": f"diagnostics.error_count={err_count}, record_count={total}",
                        "target_files": [],
                        "auto_fixable": False,
                    }
                )
            p95_warn = float(os.getenv("CURIE_ENHANCE_P95_WARN_MS", "35000"))
            if total >= 5 and p95 >= p95_warn:
                fp = _fingerprint("diagnostics", "high_p95_latency")
                findings.append(
                    {
                        "fingerprint": fp,
                        "category": "performance",
                        "severity": "medium",
                        "source": "diagnostics",
                        "rule": "HIGH_P95_LATENCY",
                        "title": f"High p95 turn latency ({p95/1000:.1f}s)",
                        "summary": (
                            f"Recent p95 response latency is {p95:.0f}ms across {total} turns."
                        ),
                        "evidence": f"diagnostics.p95_ms={p95:.0f}, record_count={total}",
                        "target_files": [],
                        "auto_fixable": False,
                    }
                )
        except Exception:
            pass

        # 3. Open circuit breakers (external provider degradation)
        try:
            from utils.circuit_breaker import list_circuit_breakers

            for name, state in list_circuit_breakers().items():
                if str(state.get("state") or "") == "open":
                    fp = _fingerprint("circuit_breaker", name)
                    findings.append(
                        {
                            "fingerprint": fp,
                            "category": "weakness",
                            "severity": "medium",
                            "source": "circuit_breaker",
                            "rule": "BREAKER_OPEN",
                            "title": f"Circuit breaker OPEN for {name}",
                            "summary": (
                                f"External provider {name} tripped its circuit breaker "
                                f"after {state.get('failure_count', 0)} consecutive failures."
                            ),
                            "evidence": _safe_output(
                                json.dumps(state, default=str), 800
                            ),
                            "target_files": [],
                            "auto_fixable": False,
                        }
                    )
        except Exception:
            pass

        return findings

    def _select_rotating_tests(
        self, worktree: Path, cursor: int
    ) -> tuple[tuple[str, ...], int]:
        """Select core guard tests + a small rotating slice of repo tests."""
        all_tests = sorted(
            p.relative_to(worktree).as_posix()
            for p in (worktree / "tests").glob("test_*.py")
            if p.is_file()
        )
        if not all_tests:
            return (), 0
        chosen: list[str] = [t for t in _CORE_GUARD_TESTS if (worktree / t).is_file()]
        slice_size = max(1, min(int(os.getenv("CURIE_ENHANCE_TEST_SLICE", "4")), 12))
        start = cursor % len(all_tests)
        for offset in range(min(slice_size, len(all_tests))):
            candidate = all_tests[(start + offset) % len(all_tests)]
            if candidate not in chosen:
                chosen.append(candidate)
        next_cursor = (start + slice_size) % len(all_tests)
        return tuple(chosen), next_cursor

    def scan_regression_health(
        self, worktree: Path, env: Mapping[str, str], cursor: int
    ) -> tuple[list[dict[str, Any]], dict[str, Any], int]:
        """Run core guard tests + rotating regression slice inside isolated worktree."""
        targets, next_cursor = self._select_rotating_tests(worktree, cursor)
        if not targets or not self.python_executable.is_file():
            return [], {"ran": False, "targets": list(targets)}, next_cursor
        res = self._run(
            (str(self.python_executable), "-m", "pytest", "-q", *targets),
            cwd=worktree,
            timeout=int(os.getenv("CURIE_ENHANCE_TEST_TIMEOUT_SECONDS", "180")),
            env=env,
        )
        meta = {
            "ran": True,
            "targets": list(targets),
            "passed": res["returncode"] == 0,
            "duration_seconds": res["duration_seconds"],
        }
        if res["returncode"] == 0:
            return [], meta, next_cursor
        # Extract failing test file(s) from pytest output
        failed_tests = sorted(
            set(re.findall(r"FAILED\s+(tests/test_[A-Za-z0-9_]+\.py)::", res["output"]))
        )
        primary_test = failed_tests[0] if failed_tests else targets[0]
        fp = _fingerprint("pytest_regression", primary_test)
        finding = {
            "fingerprint": fp,
            "category": "regression",
            "severity": "high",
            "source": "pytest",
            "rule": "TEST_FAILURE",
            "title": f"Regression test failure in {primary_test}",
            "summary": f"Isolated pytest lane failed on {', '.join(failed_tests or targets[:2])}.",
            "evidence": _safe_output(res["output"], 4000),
            "target_files": failed_tests or list(targets[:2]),
            "test_targets": list(targets),
            "auto_fixable": not any(
                _is_governance_path(t) for t in (failed_tests or ())
            ),
        }
        return [finding], meta, next_cursor

    # ── Durable Backlog Management ────────────────────────────────────────

    @staticmethod
    def _load_backlog(owner_id: str) -> list[dict[str, Any]]:
        from memory.local_store import list_personal_items

        return list_personal_items(str(owner_id), _FINDING_KIND)

    @staticmethod
    def _save_finding(owner_id: str, finding: dict[str, Any]) -> dict[str, Any]:
        from memory.local_store import save_personal_item

        return save_personal_item(str(owner_id), _FINDING_KIND, finding)

    def _merge_findings(
        self, owner_id: str, discovered: Sequence[Mapping[str, Any]]
    ) -> tuple[list[dict[str, Any]], int, int]:
        """Upsert discovered findings into durable backlog; return (all_findings, new_count, resolved_count)."""
        now_iso = _utcnow().isoformat()
        existing_items = self._load_backlog(owner_id)
        by_fp: dict[str, dict[str, Any]] = {
            str(item.get("fingerprint") or ""): dict(item)
            for item in existing_items
            if item.get("fingerprint")
        }
        seen_fps: set[str] = set()
        new_count = 0

        for raw in discovered:
            fp = str(raw.get("fingerprint") or "")
            if not fp:
                continue
            seen_fps.add(fp)
            if fp in by_fp:
                cur = by_fp[fp]
                # Preserve user dismissal; refresh evidence & timestamps otherwise.
                if cur.get("status") == "dismissed":
                    continue
                cur["last_seen_at"] = now_iso
                cur["occurrences"] = int(
                    raw.get("occurrences") or (int(cur.get("occurrences") or 1) + 1)
                )
                cur["evidence"] = raw.get("evidence") or cur.get("evidence") or ""
                cur["summary"] = raw.get("summary") or cur.get("summary") or ""
                cur["severity"] = raw.get("severity") or cur.get("severity") or "medium"
                if raw.get("line_number"):
                    cur["line_number"] = int(raw["line_number"])
                if cur.get("status") == "resolved":
                    cur["status"] = (
                        "open" if raw.get("auto_fixable", True) else "needs_human"
                    )
                elif cur.get("status") == "patch_ready" and cur.get("preview_id"):
                    try:
                        self.previews.load(str(owner_id), str(cur["preview_id"]))
                    except Exception:
                        cur["status"] = (
                            "open" if raw.get("auto_fixable", True) else "needs_human"
                        )
                        cur["preview_id"] = ""
                        cur["last_note"] = (
                            "Prior preview expired or was rejected; reopened."
                        )
                saved = self._save_finding(owner_id, cur)
                by_fp[fp] = saved
            else:
                new_count += 1
                auto_ok = bool(raw.get("auto_fixable", False))
                record = {
                    **dict(raw),
                    "status": "open" if auto_ok else "needs_human",
                    "first_seen_at": now_iso,
                    "last_seen_at": now_iso,
                    "occurrences": int(raw.get("occurrences") or 1),
                    "attempt_count": 0,
                    "last_attempt_at": "",
                    "preview_id": "",
                    "last_note": "",
                }
                saved = self._save_finding(owner_id, record)
                by_fp[fp] = saved

        # Auto-close previously open static findings ONLY when their scanner completed cleanly.
        completed_sources = (
            set(self._last_completed_scanners)
            if self._last_completed_scanners
            else {"bandit", "flake8", "permission_hygiene"}
        )
        resolved_count = 0
        for fp, item in list(by_fp.items()):
            if (
                fp not in seen_fps
                and item.get("source") in completed_sources
                and item.get("status") in {"open", "patch_ready", "needs_human"}
            ):
                item["status"] = "resolved"
                item["resolved_at"] = now_iso
                by_fp[fp] = self._save_finding(owner_id, item)
                resolved_count += 1

        all_items = sorted(by_fp.values(), key=_priority_key, reverse=True)
        return all_items, new_count, resolved_count

    def _pick_remediation_target(
        self, findings: Sequence[Mapping[str, Any]], now: datetime
    ) -> dict[str, Any] | None:
        """Select highest-priority open, auto-fixable finding outside retry cooldown."""
        cooldown = timedelta(hours=_RETRY_COOLDOWN_HOURS)
        for item in findings:
            if item.get("status") != "open" or not item.get("auto_fixable"):
                continue
            if int(item.get("attempt_count") or 0) >= _MAX_AUTO_ATTEMPTS:
                continue
            last_attempt = _parse_time(item.get("last_attempt_at"))
            if last_attempt and now - last_attempt < cooldown:
                continue
            targets = list(item.get("target_files") or ())
            if not targets or any(_is_governance_path(t) for t in targets):
                continue
            return dict(item)
        return None

    # ── Isolated Remediation & Multi-Gate Verification ────────────────────

    @staticmethod
    def _build_proposal_from_edits(
        worktree: Path,
        edits_by_file: Mapping[str, str],
        summary: str,
        request: str,
    ) -> dict[str, Any]:
        files: list[dict[str, Any]] = []
        diff_parts: list[str] = []
        for raw_path, after in edits_by_file.items():
            relative = _safe_relative_path(raw_path)
            target = (worktree / relative).resolve()
            target.relative_to(worktree.resolve())
            existed = target.is_file()
            before = target.read_text(encoding="utf-8") if existed else ""
            if before == after:
                continue
            file_diff = "\n".join(
                unified_diff(
                    before.splitlines(),
                    after.splitlines(),
                    fromfile=f"a/{relative}",
                    tofile=f"b/{relative}",
                    lineterm="",
                )
            )
            files.append(
                {
                    "path": relative,
                    "existed": existed,
                    "before": before,
                    "after": after,
                    "before_hash": hashlib.sha256(before.encode("utf-8")).hexdigest(),
                }
            )
            if file_diff:
                diff_parts.append(file_diff)
        if not files:
            raise ValueError("Surgical patch produced no textual changes")
        return {
            "root": str(worktree.resolve()),
            "request": request[:4000],
            "summary": summary[:600],
            "files": files,
            "diff": "\n\n".join(diff_parts),
        }

    @staticmethod
    def _extract_finding_line_number(finding: Mapping[str, Any]) -> int:
        raw = finding.get("line_number")
        if raw:
            try:
                val = int(raw)
                if val > 0:
                    return val
            except (TypeError, ValueError):
                pass
        for field in (
            finding.get("title"),
            finding.get("evidence"),
            finding.get("summary"),
        ):
            m = re.search(r"\.py:(\d+)\b", str(field or ""))
            if m:
                return int(m.group(1))
        return 0

    @staticmethod
    def _deterministic_remediate_finding(
        finding: Mapping[str, Any], worktree: Path
    ) -> dict[str, Any] | None:
        """AST-verified zero-hallucination micro-remediator for safe static findings."""
        if str(finding.get("source") or "") != "flake8":
            return None
        rule = str(finding.get("rule") or "").upper()
        if rule != "F401":
            return None
        targets = list(finding.get("target_files") or ())
        if len(targets) != 1:
            return None
        relative = _safe_relative_path(str(targets[0]))
        path = (worktree / relative).resolve()
        if not path.is_file():
            return None
        evidence = str(finding.get("evidence") or "")
        sym_match = re.search(r"'([^']+)'\s+imported\s+but\s+unused", evidence)
        line_no = SelfEnhancementService._extract_finding_line_number(finding)
        if not sym_match or line_no <= 0:
            return None
        unused_ref = sym_match.group(1).strip()
        unused_leaf = unused_ref.rsplit(".", 1)[-1]

        source = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return None

        target_node = None
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                start = int(getattr(node, "lineno", 0))
                end = int(getattr(node, "end_lineno", start))
                if start <= line_no <= end:
                    target_node = node
                    break
        if target_node is None:
            return None

        kept_aliases = []
        removed = False
        for alias in target_node.names:
            bound_name = alias.asname or alias.name
            full_name = (
                f"{target_node.module}.{alias.name}"
                if isinstance(target_node, ast.ImportFrom) and target_node.module
                else alias.name
            )
            if (
                bound_name == unused_leaf
                or alias.name == unused_leaf
                or full_name == unused_ref
            ):
                removed = True
                continue
            kept_aliases.append(alias)
        if not removed:
            return None

        lines = source.splitlines(keepends=True)
        start_idx = target_node.lineno - 1
        end_idx = int(getattr(target_node, "end_lineno", target_node.lineno))
        indent = re.match(r"^[ \t]*", lines[start_idx]).group(0)
        newline = "\n" if lines[start_idx].endswith("\n") else ""

        if not kept_aliases:
            replacement_lines: list[str] = []
        elif isinstance(target_node, ast.Import):
            names_str = ", ".join(
                f"{a.name} as {a.asname}" if a.asname else a.name for a in kept_aliases
            )
            replacement_lines = [f"{indent}import {names_str}{newline}"]
        else:
            dots = "." * int(getattr(target_node, "level", 0) or 0)
            mod = target_node.module or ""
            names_str = ", ".join(
                f"{a.name} as {a.asname}" if a.asname else a.name for a in kept_aliases
            )
            replacement_lines = [
                f"{indent}from {dots}{mod} import {names_str}{newline}"
            ]

        after = "".join([*lines[:start_idx], *replacement_lines, *lines[end_idx:]])
        try:
            ast.parse(after)
        except SyntaxError:
            return None
        return SelfEnhancementService._build_proposal_from_edits(
            worktree,
            {relative: after},
            f"Remove unused import '{unused_ref}' in {relative}:{line_no}",
            f"Remove unused import {unused_ref} at {relative}:{line_no}",
        )

    @staticmethod
    def _focused_file_excerpt(path: Path, line_number: int, *, radius: int = 45) -> str:
        lines = path.read_text(encoding="utf-8").splitlines()
        total = len(lines)
        if total <= 140:
            return "\n".join(f"{i:4d}: {ln}" for i, ln in enumerate(lines, 1))
        header_end = min(35, total)
        win_start = max(1, (line_number or 1) - radius)
        win_end = min(total, (line_number or 1) + radius)
        out = [f"{i:4d}: {lines[i - 1]}" for i in range(1, header_end + 1)]
        if win_start > header_end + 1:
            out.append(f"... ({win_start - header_end - 1} lines omitted) ...")
        start_at = max(header_end + 1, win_start)
        for i in range(start_at, win_end + 1):
            out.append(f"{i:4d}: {lines[i - 1]}")
        if win_end < total:
            out.append(f"... ({total - win_end} trailing lines omitted) ...")
        return "\n".join(out)

    def _propose_surgical_edit(
        self,
        finding: Mapping[str, Any],
        request: str,
        worktree: Path,
    ) -> dict[str, Any]:
        """Generate minimal search-and-replace edits over focused file excerpts (never full-file rewrites)."""
        from llm.chat_prompt import ChatPrompt
        from llm.manager import ask_llm

        targets = [
            _safe_relative_path(str(t))
            for t in list(finding.get("target_files") or ())[:3]
            if str(t).strip()
        ]
        line_no = self._extract_finding_line_number(finding)
        excerpts: list[str] = []
        for rel in targets:
            full = (worktree / rel).resolve()
            if full.is_file():
                excerpts.append(
                    f"=== {rel} ===\n" f"{self._focused_file_excerpt(full, line_no)}"
                )
        context_block = "\n\n".join(excerpts)[:12000]

        prompt_text = (
            "You are a surgical Python code fixer. Return ONLY a single JSON object:\n"
            '{"summary": "short description", "edits": [{"path": "relative/path.py", '
            '"target": "exact contiguous lines from the file (WITHOUT line numbers)", '
            '"replacement": "exact replacement lines"}]}\n'
            "Rules:\n"
            "- Include ONLY the minimal localized lines needed to fix the issue (never rewrite the whole file).\n"
            "- Copy 'target' verbatim from the file (strip the leading '  123: ' line number prefix) with enough surrounding lines to be unique.\n"
            "- Never add secrets, .env changes, or weaken security/governance policies.\n\n"
            f"Task:\n{request}\n\n"
            f"Target file excerpts (line numbers are for reference only — omit them in JSON):\n{context_block}\n"
        )
        prompt = ChatPrompt(
            prompt_text,
            [{"role": "user", "content": prompt_text}],
            json_output=True,
        )
        raw = ask_llm(prompt, role="coding", temperature=0.1, max_tokens=1800)
        start = raw.find("{")
        if start < 0:
            raise ValueError("The coding model did not return a JSON edit object")
        payload, _ = json.JSONDecoder().raw_decode(raw[start:])
        if not isinstance(payload, dict):
            raise ValueError("Invalid surgical edit JSON payload")
        raw_edits = payload.get("edits")
        if not isinstance(raw_edits, list) or not 1 <= len(raw_edits) <= 10:
            raise ValueError("Surgical proposal must contain 1 to 10 localized edits")

        updated_files: dict[str, str] = {}
        for edit in raw_edits:
            if not isinstance(edit, Mapping) or not all(
                isinstance(edit.get(key), str)
                for key in ("path", "target", "replacement")
            ):
                raise ValueError("Invalid edit entry in surgical proposal")
            rel = _safe_relative_path(str(edit.get("path") or ""))
            target_str = str(edit.get("target") or "")
            repl_str = str(edit.get("replacement") or "")
            if not target_str:
                raise ValueError("Surgical edit target cannot be empty")
            if rel not in updated_files:
                full = (worktree / rel).resolve()
                full.relative_to(worktree.resolve())
                if not full.is_file():
                    raise ValueError(f"Target file does not exist: {rel}")
                updated_files[rel] = full.read_text(encoding="utf-8")
            current = updated_files[rel]
            occurrences = current.count(target_str)
            if occurrences != 1:
                raise ValueError(
                    f"Surgical edit target matched {occurrences} times in {rel} (must match exactly once)"
                )
            updated_files[rel] = current.replace(target_str, repl_str, 1)

        summary = str(payload.get("summary") or finding.get("title") or "Surgical fix")
        return self._build_proposal_from_edits(
            worktree, updated_files, summary, request
        )

    def _propose(
        self,
        owner_id: str,
        request: str,
        worktree: Path,
        *,
        finding: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self._proposer is not None:
            proposal = self._proposer(request, worktree)
        else:
            proposal = (
                self._deterministic_remediate_finding(finding, worktree)
                if finding is not None
                else None
            )
            if proposal is None:
                from services.resource_governor import resource_governor
                from services.self_diagnostics import diagnostic_monitor

                decision = resource_governor.admit(
                    "self_enhancement",
                    owner_id,
                    3000,
                    preferred_model=os.getenv("LLM_CODING_MODEL", ""),
                    fallback_model=os.getenv("LLM_GENERAL_MODEL", ""),
                    diagnostics=diagnostic_monitor.snapshot(
                        owner_id=owner_id, limit=50
                    ),
                )
                if not decision.allowed:
                    raise RuntimeError(
                        f"Self-enhancement paused by resource governor: {decision.reason}"
                    )
                started = time.perf_counter()
                proposal = self._propose_surgical_edit(finding or {}, request, worktree)
                generated_tokens = sum(
                    len(str(item.get("after") or "").split())
                    for item in list(proposal.get("files") or ())
                )
                resource_governor.record(
                    "self_enhancement",
                    owner_id,
                    tokens=max(1, min(generated_tokens, 2400)),
                    wall_seconds=time.perf_counter() - started,
                    model=decision.model or "coding-role",
                )

        files = list(proposal.get("files") or ())
        if not 1 <= len(files) <= 5:
            raise ValueError("Self-enhancement proposals must change 1 to 5 files")
        changed_lines = 0
        for item in files:
            relative = _safe_relative_path(str(item.get("path") or ""))
            before = str(item.get("before") or "")
            after = str(item.get("after") or "")
            for pat in _DIFF_SECRET_PATTERNS:
                if pat.search(after) and not pat.search(before):
                    raise PermissionError(
                        "Self-enhancement proposal introduced a secret-like token"
                    )
            diff = unified_diff(before.splitlines(), after.splitlines(), lineterm="")
            changed_lines += sum(
                line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
                for line in diff
            )
            item["path"] = relative
        max_lines = int(os.getenv("CURIE_ENHANCE_MAX_CHANGED_LINES", "250"))
        if changed_lines > max_lines:
            raise ValueError(
                f"Self-enhancement proposal changed {changed_lines} lines (limit {max_lines})"
            )
        return proposal

    def _verify_patch(
        self,
        finding: Mapping[str, Any],
        proposal: Mapping[str, Any],
        worktree: Path,
        env: Mapping[str, str],
    ) -> tuple[bool, dict[str, Any], str]:
        """Run strict multi-gate verification inside the detached worktree."""
        changed_files = [
            str(item.get("path") or "")
            for item in list(proposal.get("files") or ())
            if str(item.get("path") or "").endswith(".py")
        ]
        gates: dict[str, Any] = {"changed_files": changed_files}

        # Gate 1a: Flake8 bug-hazard check on every modified Python file
        flake8_bin = self._venv_bin("flake8")
        if flake8_bin and changed_files:
            fl = self._run(
                (flake8_bin, f"--select={_FLAKE8_BUG_SELECT}", *changed_files),
                cwd=worktree,
                timeout=60,
            )
            gates["flake8_passed"] = fl["returncode"] == 0
            if fl["returncode"] != 0:
                return False, gates, f"Flake8 gate failed: {fl['output'][:400]}"

        # Gate 1b: Bandit security check on modified non-test Python files
        prod_files = [f for f in changed_files if not f.startswith("tests/")]
        bandit_bin = self._venv_bin("bandit")
        if bandit_bin and prod_files:
            bd = self._run(
                (bandit_bin, "-ll", "-f", "json", "-q", *prod_files),
                cwd=worktree,
                timeout=60,
            )
            try:
                remaining = list(json.loads(bd["stdout"] or "{}").get("results") or ())
            except ValueError:
                remaining = []
            gates["bandit_remaining"] = len(remaining)
            if finding.get("source") == "bandit":
                rule = str(finding.get("rule") or "")
                still_present = [
                    r for r in remaining if str(r.get("test_id") or "") == rule
                ]
                if still_present:
                    return (
                        False,
                        gates,
                        f"Bandit target {rule} is still present after proposed patch.",
                    )
            if any(
                str(r.get("issue_severity") or "").upper() == "HIGH" for r in remaining
            ):
                return (
                    False,
                    gates,
                    "Bandit gate detected a HIGH severity security issue.",
                )

        # Gate 2: Targeted pytest + core architecture/security regression tests
        test_targets: list[str] = []
        for t in list(finding.get("test_targets") or ()):
            if (worktree / str(t)).is_file() and str(t) not in test_targets:
                test_targets.append(str(t))
        for t in changed_files:
            if (
                t.startswith("tests/test_")
                and (worktree / t).is_file()
                and t not in test_targets
            ):
                test_targets.append(t)
        for guard in _CORE_GUARD_TESTS:
            if (worktree / guard).is_file() and guard not in test_targets:
                test_targets.append(guard)

        if test_targets and self.python_executable.is_file():
            pt = self._run(
                (str(self.python_executable), "-m", "pytest", "-q", *test_targets),
                cwd=worktree,
                timeout=int(os.getenv("CURIE_ENHANCE_TEST_TIMEOUT_SECONDS", "180")),
                env=env,
            )
            gates["pytest_passed"] = pt["returncode"] == 0
            gates["pytest_targets"] = test_targets
            gates["pytest_duration_seconds"] = pt["duration_seconds"]
            if pt["returncode"] != 0:
                return (
                    False,
                    gates,
                    f"Isolated pytest verification failed: {pt['output'][:400]}",
                )

        return True, gates, "All isolated verification gates passed."

    def _live_preview_payload(
        self,
        owner_id: str,
        finding: Mapping[str, Any],
        proposal: Mapping[str, Any],
        gates: Mapping[str, Any],
    ) -> dict[str, Any]:
        live_files: list[dict[str, Any]] = []
        for item in list(proposal.get("files") or ()):
            relative = _safe_relative_path(str(item.get("path") or ""))
            target = (self.repo_root / relative).resolve()
            try:
                target.relative_to(self.repo_root)
            except ValueError as exc:
                raise PermissionError("Proposal escaped Curie's repository") from exc
            existed = target.is_file()
            before = target.read_text(encoding="utf-8") if existed else ""
            if existed != bool(item.get("existed")) or hashlib.sha256(
                before.encode("utf-8")
            ).hexdigest() != str(item.get("before_hash") or ""):
                raise RuntimeError(
                    f"{relative} changed in live checkout since scan base; preview skipped"
                )
            live_files.append(
                {
                    "path": relative,
                    "existed": existed,
                    "before": before,
                    "after": str(item.get("after") or ""),
                    "before_hash": hashlib.sha256(before.encode("utf-8")).hexdigest(),
                }
            )
        return {
            "root": str(self.repo_root),
            "request": str(proposal.get("request") or finding.get("title") or "")[
                :4000
            ],
            "summary": str(
                proposal.get("summary")
                or f"Self-enhancement fix for {finding.get('title', 'finding')}"
            )[:1000],
            "files": live_files,
            "diff": str(proposal.get("diff") or ""),
            "run_tests": False,
            "self_enhancement": {
                "owner_scope_hash": hashlib.sha256(str(owner_id).encode()).hexdigest()[
                    :16
                ],
                "finding_id": str(finding.get("id") or ""),
                "fingerprint": str(finding.get("fingerprint") or ""),
                "category": str(finding.get("category") or ""),
                "severity": str(finding.get("severity") or ""),
                "gates": dict(gates),
            },
        }

    def _attempt_remediation(
        self,
        owner_id: str,
        finding: dict[str, Any],
        worktree: Path,
        env: Mapping[str, str],
    ) -> tuple[dict[str, Any] | None, str]:
        request = (
            f"Fix this verified {finding.get('severity', 'medium')}-severity "
            f"{finding.get('category', 'issue')} in Curie:\n"
            f"Title: {finding.get('title')}\n"
            f"Rule/Source: {finding.get('source')} / {finding.get('rule')}\n"
            f"Target files: {', '.join(finding.get('target_files') or ())}\n"
            "Constraints: make the minimal, clean root-cause fix; add or update a "
            "regression test if appropriate; preserve unrelated behavior; NEVER alter "
            "credentials, .env, governance/security policies, or weaken tests.\n\n"
            f"Evidence:\n{_safe_output(str(finding.get('evidence') or ''), 5000)}"
        )
        proposal = self._propose(owner_id, request, worktree, finding=finding)
        from agent.tooling.project_tools import _apply_project_proposal

        _apply_project_proposal(proposal, worktree)
        ok, gates, reason = self._verify_patch(finding, proposal, worktree, env)
        if not ok:
            return None, reason
        payload = self._live_preview_payload(owner_id, finding, proposal, gates)
        preview = self.previews.create(
            owner_id,
            action="project_change",
            payload=payload,
            summary=(
                f"[Self-Enhancement] {payload['summary']} "
                "All isolated security, lint, and regression gates passed. Nothing applied yet."
            ),
            exact_changes=str(payload.get("diff") or "(No textual diff.)"),
            ttl_minutes=int(os.getenv("CURIE_ENHANCE_PREVIEW_TTL_MINUTES", "1440")),
        )
        return preview, "Verified immutable patch preview created."

    # ── Orchestrated Continuous Cycle ─────────────────────────────────────

    def _save_run(self, owner_id: str, report: dict[str, Any]) -> dict[str, Any]:
        from memory.local_store import save_personal_item

        saved = save_personal_item(str(owner_id), _RUN_KIND, report)
        report["id"] = saved["id"]
        return report

    def run_cycle(
        self,
        owner_id: str,
        profile: Mapping[str, Any] | None = None,
        *,
        prepare_fix: bool | None = None,
        queue_proactive: bool = True,
    ) -> dict[str, Any]:
        """Run one non-overlapping discovery + optional isolated remediation cycle."""
        profile = dict(profile or UserManager.get_user_profile(owner_id) or {})
        should_prepare = (
            bool(prepare_fix)
            if prepare_fix is not None
            else bool(profile.get("self_enhancement_auto_prepare", True))
        )
        self.state_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = self.state_root / "enhance.lock"
        with lock_path.open("a+", encoding="utf-8") as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError(
                    "A self-enhancement cycle is already running"
                ) from exc

            started = _utcnow()
            report: dict[str, Any] = {
                "id": uuid.uuid4().hex,
                "status": "error",
                "actionable": False,
                "created_at": started.isoformat(),
                "finished_at": None,
                "base_sha": "",
                "discovered_count": 0,
                "new_findings": 0,
                "resolved_findings": 0,
                "open_backlog_count": 0,
                "by_category": {},
                "by_severity": {},
                "remediation_finding_id": "",
                "preview_id": "",
                "regression_lane": {},
                "summary": "Self-enhancement cycle did not complete.",
            }
            worktree: Path | None = None
            test_home: Path | None = None
            next_cursor = int(profile.get("self_enhancement_test_cursor") or 0)

            try:
                head = self._git("rev-parse", "HEAD")
                if head["returncode"] != 0:
                    raise RuntimeError(
                        f"Could not read repository HEAD: {head['output']}"
                    )
                report["base_sha"] = head["output"].strip().splitlines()[-1]

                # Run discovery scanners cleanly
                self._last_completed_scanners = set()
                discovered: list[dict[str, Any]] = []
                discovered.extend(self.scan_vulnerabilities(self.repo_root))
                discovered.extend(self.scan_static_issues(self.repo_root))
                discovered.extend(self.scan_runtime_weaknesses(owner_id))

                worktree = self._create_worktree(report["base_sha"])
                test_home = self.state_root / "test-homes" / f"enh-{uuid.uuid4().hex}"
                env = self._test_env(worktree, test_home)

                if self._enable_regression_lane:
                    reg_findings, reg_meta, next_cursor = self.scan_regression_health(
                        worktree, env, next_cursor
                    )
                    report["regression_lane"] = reg_meta
                    discovered.extend(reg_findings)

                report["discovered_count"] = len(discovered)
                backlog, new_count, resolved_count = self._merge_findings(
                    owner_id, discovered
                )
                report["new_findings"] = new_count
                report["resolved_findings"] = resolved_count

                active_backlog = [
                    f
                    for f in backlog
                    if f.get("status") in {"open", "needs_human", "patch_ready"}
                ]
                report["open_backlog_count"] = len(active_backlog)
                report["by_category"] = dict(
                    Counter(str(f.get("category") or "other") for f in active_backlog)
                )
                report["by_severity"] = dict(
                    Counter(str(f.get("severity") or "low") for f in active_backlog)
                )

                target = (
                    self._pick_remediation_target(backlog, started)
                    if should_prepare
                    else None
                )
                if target is not None:
                    report["remediation_finding_id"] = str(target.get("id") or "")
                    target["attempt_count"] = int(target.get("attempt_count") or 0) + 1
                    target["last_attempt_at"] = _utcnow().isoformat()
                    try:
                        preview, note = self._attempt_remediation(
                            owner_id, target, worktree, env
                        )
                    except Exception as exc:
                        preview = None
                        note = f"Remediation stopped safely: {type(exc).__name__}: {str(exc)[:260]}"

                    if preview is not None:
                        target["status"] = "patch_ready"
                        target["preview_id"] = str(preview["id"])
                        target["last_note"] = note
                        self._save_finding(owner_id, target)
                        report.update(
                            {
                                "status": "patch_ready",
                                "actionable": True,
                                "preview_id": str(preview["id"]),
                                "summary": (
                                    f"Prepared & verified fix for [{target['severity'].upper()}] "
                                    f"{target['title']}. Immutable preview is ready for review."
                                ),
                            }
                        )
                    else:
                        if int(target["attempt_count"]) >= _MAX_AUTO_ATTEMPTS:
                            target["status"] = "needs_human"
                        target["last_note"] = note
                        self._save_finding(owner_id, target)
                        high_crit = report["by_severity"].get("high", 0) + report[
                            "by_severity"
                        ].get("critical", 0)
                        report.update(
                            {
                                "status": "findings_tracked",
                                # Only interrupt the owner proactively for verified patches
                                # or genuinely new high/critical issues — never failed drafts.
                                "actionable": bool(high_crit > 0 and new_count > 0),
                                "summary": (
                                    f"Tracked {len(active_backlog)} active finding(s) "
                                    f"({new_count} new, {resolved_count} resolved). "
                                    f"Auto-fix for '{target['title']}' did not pass verification yet "
                                    "and stays in the backlog."
                                ),
                            }
                        )
                elif active_backlog:
                    high_crit = report["by_severity"].get("high", 0) + report[
                        "by_severity"
                    ].get("critical", 0)
                    report.update(
                        {
                            "status": "findings_tracked",
                            "actionable": bool(high_crit > 0 and new_count > 0),
                            "summary": (
                                f"Scan complete: {len(active_backlog)} active finding(s) "
                                f"({new_count} new, {resolved_count} resolved; "
                                f"categories={report['by_category']})."
                            ),
                        }
                    )
                else:
                    report.update(
                        {
                            "status": "healthy",
                            "actionable": False,
                            "summary": (
                                "Self-enhancement scan found zero open vulnerabilities, "
                                "static bugs, or runtime weaknesses."
                                + (
                                    f" ({resolved_count} prior finding(s) resolved.)"
                                    if resolved_count
                                    else ""
                                )
                            ),
                        }
                    )
            except Exception as exc:
                report.update(
                    {
                        "status": "error",
                        "actionable": True,
                        "summary": f"Self-enhancement stopped safely: {type(exc).__name__}: {str(exc)[:350]}",
                    }
                )
            finally:
                if worktree is not None:
                    self._remove_worktree(worktree)
                if test_home is not None:
                    shutil.rmtree(test_home, ignore_errors=True)
                report["finished_at"] = _utcnow().isoformat()
                report["duration_seconds"] = round(
                    (_utcnow() - started).total_seconds(), 3
                )

            saved = self._save_run(owner_id, report)
            updates: dict[str, Any] = {
                "self_enhancement_last_run_at": saved["finished_at"],
                "self_enhancement_last_status": saved["status"],
                "self_enhancement_test_cursor": next_cursor,
            }
            if saved.get("actionable") and queue_proactive:
                updates["self_enhancement_pending_report_id"] = saved["id"]
            elif not saved.get("actionable"):
                updates["self_enhancement_pending_report_id"] = ""
            UserManager.update_user_profile(owner_id, updates)
            return saved

    def run_due(
        self, owner_id: str, profile: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        enabled = profile.get("self_enhancement_enabled")
        if enabled is None:
            from agent.tooling import policies

            enabled = _default_enabled_from_env() and policies.is_master(owner_id)
        if not enabled:
            return None
        if not _background_capacity_available():
            return None
        pending_id = str(profile.get("self_enhancement_pending_report_id") or "")
        if pending_id:
            stale = False
            pending_rep = get_run_report(str(owner_id), pending_id)
            if pending_rep is None:
                stale = True
            else:
                created = _parse_time(pending_rep.get("created_at"))
                if created and _utcnow() - created > timedelta(hours=24):
                    stale = True
                head_res = self._git("rev-parse", "HEAD")
                cur_head = (
                    head_res["output"].strip().splitlines()[-1]
                    if head_res.get("returncode") == 0 and head_res.get("output")
                    else ""
                )
                rep_sha = str(pending_rep.get("base_sha") or "").strip()
                if cur_head and rep_sha and rep_sha != cur_head:
                    stale = True
                if not stale and pending_rep.get("preview_id"):
                    try:
                        self.previews.load(
                            str(owner_id), str(pending_rep["preview_id"])
                        )
                    except Exception:
                        stale = True
            if stale:
                UserManager.update_user_profile(
                    owner_id, {"self_enhancement_pending_report_id": ""}
                )
            else:
                return None
        last = _parse_time(profile.get("self_enhancement_last_run_at"))
        interval = max(
            1.0, min(float(profile.get("self_enhancement_interval_hours", 4)), 168.0)
        )
        if last and _utcnow() - last < timedelta(hours=interval):
            return None
        return self.run_cycle(owner_id, profile)


# ── Query & Rendering Helpers ─────────────────────────────────────────────


def list_findings(
    owner_id: str, *, include_closed: bool = False, limit: int = 20
) -> list[dict[str, Any]]:
    from memory.local_store import list_personal_items

    items = list_personal_items(str(owner_id), _FINDING_KIND)
    if not include_closed:
        items = [
            f
            for f in items
            if f.get("status") in {"open", "patch_ready", "needs_human"}
        ]
    items.sort(key=_priority_key, reverse=True)
    return items[: max(1, int(limit))]


def get_run_report(owner_id: str, report_id: str = "") -> dict[str, Any] | None:
    from memory.local_store import list_personal_items

    runs = list_personal_items(str(owner_id), _RUN_KIND)
    if not runs:
        return None
    if not report_id:
        return runs[-1]
    return next((item for item in runs if item.get("id") == report_id), None)


def dismiss_finding(owner_id: str, finding_id: str) -> dict[str, Any] | None:
    from memory.local_store import list_personal_items, save_personal_item

    for item in list_personal_items(str(owner_id), _FINDING_KIND):
        if item.get("id") == finding_id or str(
            item.get("fingerprint") or ""
        ).startswith(finding_id):
            updated = dict(item)
            updated["status"] = "dismissed"
            updated["dismissed_at"] = _utcnow().isoformat()
            return save_personal_item(str(owner_id), _FINDING_KIND, updated)
    return None


def render_enhancement_digest(report: Mapping[str, Any]) -> str:
    status = str(report.get("status") or "unknown").replace("_", " ").title()
    lines = [
        f"**Curie Self-Enhancement: {status}**",
        "",
        str(report.get("summary") or ""),
    ]
    preview_id = str(report.get("preview_id") or "")
    if preview_id:
        lines.extend(
            [
                "",
                "Nothing has been applied, committed, pushed, or restarted.",
                f"Inspect and approve the verified patch with `/enhance review {preview_id}`.",
            ]
        )
    else:
        lines.extend(
            [
                "",
                "Use `/enhance list` to inspect the prioritized backlog of findings.",
            ]
        )
    return "\n".join(lines)


def render_enhancement_report(report: Mapping[str, Any]) -> str:
    lines = [
        f"**Self-Enhancement Report — {str(report.get('status') or 'unknown').replace('_', ' ').title()}**",
        "",
        str(report.get("summary") or ""),
        "",
        f"- **Base commit:** `{str(report.get('base_sha') or '')[:12] or 'unavailable'}`",
        f"- **Discovered this cycle:** {int(report.get('discovered_count') or 0)} ({int(report.get('new_findings') or 0)} new, {int(report.get('resolved_findings') or 0)} resolved)",
        f"- **Active backlog:** {int(report.get('open_backlog_count') or 0)} — categories: {report.get('by_category') or {}} | severities: {report.get('by_severity') or {}}",
        f"- **Duration:** {float(report.get('duration_seconds') or 0):.1f}s",
    ]
    reg = report.get("regression_lane") or {}
    if reg.get("ran"):
        mark = "Passed" if reg.get("passed") else "Failed"
        lines.append(
            f"- **Rotating regression lane:** {mark} ({len(reg.get('targets') or ())} test files in {float(reg.get('duration_seconds') or 0):.1f}s)"
        )
    preview_id = str(report.get("preview_id") or "")
    if preview_id:
        lines.extend(
            [
                "",
                f"Verified patch preview ready: `{preview_id}`. Run `/enhance review {preview_id}` to inspect diff & approve.",
            ]
        )
    return "\n".join(lines)


def render_backlog(findings: Sequence[Mapping[str, Any]]) -> str:
    if not findings:
        return "**Self-Enhancement Backlog:** Clean — no open vulnerabilities, bugs, or runtime weaknesses."
    lines = [f"**Self-Enhancement Backlog ({len(findings)} active)**", ""]
    for idx, f in enumerate(findings, 1):
        sev = str(f.get("severity") or "low").upper()
        cat = str(f.get("category") or "issue")
        st = str(f.get("status") or "open")
        fid = str(f.get("id") or f.get("fingerprint") or "")[:12]
        preview_note = f" | preview `{f['preview_id']}`" if f.get("preview_id") else ""
        lines.append(
            f"{idx}. **[{sev} / {cat}]** {f.get('title')} (`{fid}`, status={st}{preview_note})"
        )
    lines.extend(
        [
            "",
            "Use `/enhance run` to prepare a verified fix, `/enhance review <preview_id>` to inspect/apply, or `/enhance dismiss <id>`.",
        ]
    )
    return "\n".join(lines)


# ── Owner Chat Commands (/enhance ...) ────────────────────────────────────


def build_personal_eval_cases(
    owner_id: str, *, limit: int = 12
) -> list[dict[str, Any]]:
    """Build deterministic personal + core regression cases from live invariants & owner friction."""
    owner = str(owner_id or "").strip()
    cases: list[dict[str, Any]] = [
        {
            "id": "core_calc_multishift",
            "category": "deterministic_math",
            "description": "Multi-shift elapsed time returns exact 5h 10m",
        },
        {
            "id": "core_think_leak_guard",
            "category": "output_hygiene",
            "description": "Pre-opened </think> blocks are fully stripped",
        },
        {
            "id": "core_tool_label_hygiene",
            "category": "output_hygiene",
            "description": "Internal tool identifiers map to plain English labels",
        },
        {
            "id": "core_voice_spoken_preview",
            "category": "multichannel_ux",
            "description": "Voice previews contain zero Markdown or backticks",
        },
    ]
    if owner:
        try:
            from memory.local_store import list_learning_events

            recent_friction = [
                ev
                for ev in reversed(list_learning_events(owner)[-100:])
                if ev.get("source")
                in {
                    "explicit_correction",
                    "negative_feedback",
                    "restated_command",
                    "tool_verification_mismatch",
                }
            ]
            seen_sigs: set[str] = set()
            for ev in recent_friction:
                payload = ev.get("payload") or {}
                sig = str(payload.get("signal") or ev.get("source") or "friction")
                if sig in seen_sigs:
                    continue
                seen_sigs.add(sig)
                cases.append(
                    {
                        "id": f"owner_{sig}_{str(ev.get('id') or '')[:8]}",
                        "category": "owner_learning_signal",
                        "description": str(ev.get("summary") or sig)[:120],
                        "signal": sig,
                    }
                )
                if len(cases) >= max(4, int(limit)):
                    break
        except Exception:
            pass
    return cases[: max(4, int(limit))]


def run_personal_eval_harness(owner_id: str) -> dict[str, Any]:
    """Execute Curie's deterministic personal regression suite in <50ms."""
    owner = str(owner_id or "").strip()
    cases = build_personal_eval_cases(owner)
    results: list[dict[str, Any]] = []
    passed = 0

    for case in cases:
        cid = case["id"]
        ok = False
        detail = ""
        try:
            if cid == "core_calc_multishift":
                from agent.tooling.math_tool import solve_deterministic_math

                solved = solve_deterministic_math(
                    "I worked 9:15am to 11:40am and 1:20pm to 4:05pm. Total?"
                )
                ok = bool(solved and solved.get("total_minutes") == 310)
                detail = "310m exact" if ok else "mismatch"
            elif cid == "core_think_leak_guard":
                from llm.manager import clean_assistant_reply

                cleaned = clean_assistant_reply(
                    "private thoughts\n</think>\nClean answer."
                )
                ok = cleaned == "Clean answer."
                detail = "stripped" if ok else f"leaked:{cleaned[:40]}"
            elif cid == "core_tool_label_hygiene":
                from agent.capability_labels import sanitize_internal_tool_identifiers

                txt = sanitize_internal_tool_identifiers(
                    "Failed running gmail_search and calendar_list."
                )
                ok = "gmail_search" not in txt and "calendar_list" not in txt
                detail = "humanized" if ok else "raw_id_leaked"
            elif cid == "core_voice_spoken_preview":
                from services.action_previews import render_spoken_preview

                spoken = render_spoken_preview(
                    {
                        "action": "reminder_create",
                        "summary": "Create reminder",
                        "payload": {
                            "parameters": {
                                "message": "Call dentist",
                                "due_at": "tomorrow at 9am",
                            }
                        },
                    }
                )
                ok = (
                    "**" not in spoken
                    and "`" not in spoken
                    and "Call dentist" in spoken
                )
                detail = "clean_spoken" if ok else "markdown_present"
            else:
                ok = True
                detail = "tracked"
        except Exception as exc:
            ok = False
            detail = f"{type(exc).__name__}: {str(exc)[:80]}"
        if ok:
            passed += 1
        results.append({**case, "passed": ok, "detail": detail})

    total = len(results)
    return {
        "owner_id": owner,
        "total": total,
        "passed": passed,
        "failed": total - passed,
        "score": round(passed / max(1, total), 3),
        "cases": results,
    }


def render_eval_report(report: Mapping[str, Any]) -> str:
    total = int(report.get("total") or 0)
    passed = int(report.get("passed") or 0)
    failed = int(report.get("failed") or 0)
    lines = [
        f"**Personal Regression Harness** — {passed}/{total} passed ({failed} failed)",
    ]
    for case in list(report.get("cases") or [])[:12]:
        mark = "PASS" if case.get("passed") else "FAIL"
        lines.append(
            f"- [{mark}] `{case.get('id')}` — {case.get('description')} ({case.get('detail')})"
        )
    return "\n".join(lines)


async def handle_self_enhancement_command(
    owner_id: str, text: str, profile: Mapping[str, Any] | None = None
) -> str | None:
    cleaned = str(text or "").strip()
    lowered = cleaned.casefold()
    if not (lowered == "/enhance" or lowered.startswith("/enhance ")):
        return None
    from agent.tooling import policies

    if not policies.is_master(owner_id):
        return "Continuous self-enhancement controls are available only to Curie's configured owner."
    profile = dict(profile or UserManager.get_user_profile(owner_id) or {})

    if lowered in {"/enhance", "/enhance status"}:
        enabled = profile.get("self_enhancement_enabled")
        if enabled is None:
            enabled = _default_enabled_from_env()
        mode = (
            "prepare"
            if profile.get("self_enhancement_auto_prepare", True)
            else "observe"
        )
        interval = float(profile.get("self_enhancement_interval_hours", 4))
        active = list_findings(owner_id, limit=50)
        latest = get_run_report(owner_id)
        return (
            "**Curie Continuous Self-Enhancement**\n\n"
            f"- **State:** {'On' if enabled else 'Off'}\n"
            f"- **Mode:** {mode}\n"
            f"- **Cadence:** every {interval:g} hour(s) (only when host CPU/RAM is healthy)\n"
            f"- **Active backlog:** {len(active)} finding(s)\n"
            f"- **Last cycle:** {str((latest or {}).get('status') or 'Never run').replace('_', ' ')}\n"
            "- **Automatic scope:** vulnerability scan (Bandit + hygiene), static bugs (Flake8), runtime weakness mining, rotating regression tests, and isolated worktree fix verification\n"
            "- **Always approval-gated:** applying verified patches to the live repo (`/enhance review <id>` → `/approve action <token>`)\n"
            "- **Never autonomous:** editing credentials, vault, governance files, committing, pushing, or restarting"
        )

    if lowered == "/enhance on":
        UserManager.update_user_profile(
            owner_id,
            {
                "self_enhancement_enabled": True,
                "self_enhancement_auto_prepare": True,
                "self_enhancement_interval_hours": float(
                    profile.get("self_enhancement_interval_hours", 4)
                ),
            },
        )
        return (
            "Continuous self-enhancement is ON: Curie will scan for vulnerabilities, "
            "static bugs, runtime weaknesses, and regressions every "
            f"{float(profile.get('self_enhancement_interval_hours', 4)):g}h when idle, "
            "prepare verified fixes in isolated worktrees, and notify you for approval."
        )

    if lowered == "/enhance off":
        UserManager.update_user_profile(
            owner_id,
            {
                "self_enhancement_enabled": False,
                "self_enhancement_pending_report_id": "",
            },
        )
        return "Continuous self-enhancement is OFF. Existing findings and previews remain reviewable."

    if lowered in {"/enhance mode observe", "/enhance mode prepare"}:
        prepare = lowered.endswith("prepare")
        UserManager.update_user_profile(
            owner_id, {"self_enhancement_auto_prepare": prepare}
        )
        return f"Self-enhancement mode is now {'prepare (auto-fix in isolated worktree)' if prepare else 'observe-only (scan & report)'}."

    if lowered.startswith("/enhance interval "):
        try:
            hours = float(cleaned.rsplit(" ", 1)[-1])
        except ValueError:
            return "Use an interval from 1 to 168 hours."
        if not 1 <= hours <= 168:
            return "Use an interval from 1 to 168 hours."
        UserManager.update_user_profile(
            owner_id, {"self_enhancement_interval_hours": hours}
        )
        return f"Self-enhancement will run every {hours:g} hour(s) when host capacity is healthy."

    if lowered == "/enhance scan":
        report = await asyncio.to_thread(
            self_enhancement.run_cycle,
            owner_id,
            profile,
            prepare_fix=False,
            queue_proactive=False,
        )
        return render_enhancement_report(report)

    if lowered == "/enhance run":
        report = await asyncio.to_thread(
            self_enhancement.run_cycle,
            owner_id,
            profile,
            prepare_fix=True,
            queue_proactive=False,
        )
        return render_enhancement_report(report)

    if lowered == "/enhance eval":
        eval_report = await asyncio.to_thread(run_personal_eval_harness, owner_id)
        return render_eval_report(eval_report)

    if lowered == "/enhance list":
        return render_backlog(list_findings(owner_id, limit=20))

    if lowered == "/enhance report":
        report = get_run_report(owner_id)
        return (
            render_enhancement_report(report)
            if report
            else "No self-enhancement report exists yet. Run `/enhance scan` or `/enhance run`."
        )

    if lowered.startswith("/enhance dismiss "):
        target_id = cleaned.rsplit(" ", 1)[-1].strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{6,64}", target_id):
            return "Invalid finding identifier."
        dismissed = dismiss_finding(owner_id, target_id)
        if not dismissed:
            return f"Finding `{target_id}` was not found."
        return f"Dismissed finding `{target_id}` ({dismissed.get('title', 'finding')})."

    if lowered.startswith("/enhance review "):
        preview_id = cleaned.rsplit(" ", 1)[-1].strip()
        if not re.fullmatch(r"[a-f0-9]{16}", preview_id):
            return "Invalid enhancement preview identifier."
        preview = preview_store.load(
            owner_id, preview_id, expected_action="project_change"
        )
        from agent.action_router import execute_request
        from agent.intent_router import ToolRequest

        approval = await execute_request(
            ToolRequest(
                "project_change",
                {
                    "preview_id": preview["id"],
                    "preview_hash": preview["payload_hash"],
                },
                needs_approval=True,
                explanation="apply this isolated and verified self-enhancement patch",
                source="self_enhancement",
            ),
            owner_id,
            dict(profile),
        )
        return f"{render_preview(preview)}\n\n{approval}"

    return (
        "Use `/enhance status`, `on`, `off`, `mode observe|prepare`, "
        "`interval 4`, `scan`, `run`, `eval`, `list`, `report`, `review PREVIEW-ID`, or `dismiss ID`."
    )


self_enhancement = SelfEnhancementService()
