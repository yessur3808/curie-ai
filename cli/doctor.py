# cli/doctor.py
"""
System diagnostics for Curie AI.
Checks Python version, dependencies, environment variables, connectivity, etc.
"""

from __future__ import annotations

import sys
import os
import importlib
from pathlib import Path

try:
    from rich.console import Console
    from rich.table import Table
    from rich import box

    RICH_AVAILABLE = True
except ImportError:
    RICH_AVAILABLE = False

_console = Console() if RICH_AVAILABLE else None

# ─── helpers ─────────────────────────────────────────────────────────────────

_OK = "✅"
_WARN = "⚠️ "
_FAIL = "❌"


def _check(
    label: str, ok: bool, detail: str = "", warn_only: bool = False
) -> tuple[str, str, str]:
    icon = _OK if ok else (_WARN if warn_only else _FAIL)
    return (icon, label, detail)


# ─── individual checks ────────────────────────────────────────────────────────


def _check_python() -> list[tuple[str, str, str]]:
    v = sys.version_info
    ok = v >= (3, 10)
    return [
        _check(
            f"Python {v.major}.{v.minor}.{v.micro}",
            ok,
            "Requires >= 3.10" if not ok else "",
        )
    ]


def _check_core_deps() -> list[tuple[str, str, str]]:
    core = [
        "fastapi",
        "uvicorn",
        "sqlite3",
        "dotenv",
        "requests",
        "httpx",
        "rich",
    ]
    rows = []
    for mod in core:
        try:
            m = importlib.import_module(mod)
            ver = getattr(m, "__version__", getattr(m, "sqlite_version", "?"))
            rows.append(_check(mod, True, ver))
        except ImportError:
            rows.append(_check(mod, False, "not installed"))
    return rows


def _check_optional_deps() -> list[tuple[str, str, str]]:
    optional = [
        ("psutil", "System metrics (curie metrics)"),
        ("telegram", "Telegram connector"),
        ("discord", "Discord connector"),
        ("slack_bolt", "Slack connector"),
        ("llama_cpp", "Local LLM (llama-cpp-python)"),
        ("psycopg2", "PostgreSQL backend (optional)"),
        ("pymongo", "MongoDB backend (optional)"),
        ("pynvml", "NVIDIA GPU monitoring"),
    ]
    rows = []
    for mod, desc in optional:
        try:
            importlib.import_module(mod)
            rows.append((_OK, f"{mod} ({desc})", "installed"))
        except ImportError:
            rows.append((_WARN, f"{mod} ({desc})", "not installed (optional)"))
    return rows


def _check_env_vars() -> list[tuple[str, str, str]]:
    # Load .env if present
    env_path = Path(__file__).resolve().parent.parent / ".env"
    if env_path.exists():
        try:
            from dotenv import load_dotenv

            load_dotenv(env_path, override=False)
        except ImportError:
            pass

    optional_env = [
        "CURIE_LOCAL_MEMORY_DB",
        "TELEGRAM_BOT_TOKEN",
        "DISCORD_BOT_TOKEN",
        "SLACK_BOT_TOKEN",
        "MASTER_USER_ID",
        "LLM_PROVIDER_PRIORITY",
        "RUN_API",
        "RUN_TELEGRAM",
        "POSTGRES_DSN",
        "MONGODB_URI",
    ]
    rows = []
    for k in optional_env:
        val = os.getenv(k)
        rows.append(_check(k, True, "set" if val else "not set", warn_only=True))
    return rows


def _check_storage_and_native() -> list[tuple[str, str, str]]:
    rows = []
    try:
        import sqlite3
        from memory import local_store

        db_path = Path(local_store._PATH)
        if db_path.exists():
            with sqlite3.connect(db_path, timeout=5) as conn:
                check = conn.execute("PRAGMA quick_check").fetchone()
            ok = bool(check and check[0] == "ok")
            wal_path = Path(f"{db_path}-wal")
            wal_mb = (
                wal_path.stat().st_size / (1024 * 1024) if wal_path.exists() else 0.0
            )
            detail = f"{db_path.name} ({check[0] if check else 'unknown'}, WAL {wal_mb:.1f} MB)"
            rows.append(_check("SQLite memory store", ok, detail))
        else:
            rows.append(
                _check(
                    "SQLite memory store",
                    True,
                    f"will initialize at {db_path}",
                    warn_only=True,
                )
            )
    except Exception as exc:
        rows.append(_check("SQLite memory store", False, str(exc)))

    native_modules = [
        ("_curie_runtime_kernel", "Runtime kernel"),
        ("_curie_task_engine", "Durable task engine"),
        ("_curie_connector_gateway", "Connector delivery gateway"),
        ("_curie_device_resolver", "Device & entity resolver"),
        ("_curie_media_transport", "Media & audio transport"),
        ("_curie_memory_kernel", "Memory retrieval kernel"),
        ("_curie_api_voice_runtime", "API & voice runtime"),
    ]
    available = []
    missing = []
    for mod, _label in native_modules:
        try:
            importlib.import_module(mod)
            available.append(mod)
        except Exception:
            missing.append(mod)
    rows.append(
        _check(
            "Native Rust extensions",
            not missing,
            (
                f"{len(available)}/{len(native_modules)} loaded"
                + (f" (missing: {', '.join(missing)})" if missing else "")
            ),
            warn_only=True,
        )
    )
    return rows


def _check_services() -> list[tuple[str, str, str]]:
    rows = []
    # Check if main.py exists
    main_py = Path(__file__).resolve().parent.parent / "main.py"
    rows.append(_check("main.py", main_py.exists(), str(main_py)))

    # Check assets/personality dir
    assets = Path(__file__).resolve().parent.parent / "assets" / "personality"
    rows.append(_check("Personality assets", assets.exists(), str(assets)))

    # Check pid file / daemon
    from cli.daemon import get_status

    st = get_status()
    rows.append(
        _check(
            "Curie daemon",
            st["running"],
            f"PID {st['pid']} running" if st["running"] else "not running",
            warn_only=True,
        )
    )
    return rows


def _check_accelerators() -> list[tuple[str, str, str]]:
    """Report the same hardware view used by the automatic router."""
    from llm.accelerators import hardware_status

    status = hardware_status()
    return [
        _check("CPU inference", status["cpu"], "available"),
        _check(
            "Radeon GPU inference",
            status["gpu"],
            (
                "available; full offload selected"
                if status["gpu"]
                else "render device unavailable; CPU fallback active"
            ),
            warn_only=True,
        ),
        _check(
            "Ryzen AI NPU inference",
            status["npu"],
            (
                f"available; model={status['npu_model']} routing={status['npu_routing']}"
                if status["npu"]
                else "NPU device or direct FastFlow runtime unavailable"
            ),
            warn_only=True,
        ),
        _check(
            "Accelerator policy",
            True,
            f"mode={status['mode']} gpu_layers={status['llama_gpu_layers']}",
        ),
    ]


def _check_network() -> list[tuple[str, str, str]]:
    rows = []
    try:
        import socket

        with socket.create_connection(("api.telegram.org", 443), timeout=3):
            pass
        rows.append(_check("DNS & TLS connectivity (api.telegram.org)", True))
    except Exception as e:
        rows.append(_check("DNS & TLS connectivity", False, str(e), warn_only=True))

    try:
        import requests

        r = requests.get("https://api.telegram.org", timeout=4)
        rows.append(
            _check(
                "HTTP connectivity (Telegram)",
                r.status_code < 500,
                f"HTTP {r.status_code}",
            )
        )
    except Exception as e:
        rows.append(
            _check("HTTP connectivity (Telegram)", False, str(e), warn_only=True)
        )

    return rows


# ─── main public function ─────────────────────────────────────────────────────


def run_doctor(verbose: bool = False) -> int:
    """
    Run all checks and print a report.

    Returns 0 if everything is OK, 1 if there are failures.
    """
    from cli.ui import spinner as _spinner  # noqa: PLC0415

    # Wrap the slow network check in a spinner
    with _spinner("Checking network connectivity…"):
        network_rows = _check_network()

    all_checks: list[tuple[str, list[tuple[str, str, str]]]] = [
        ("Python Runtime", _check_python()),
        ("Core Dependencies", _check_core_deps()),
        ("Optional Dependencies", _check_optional_deps()),
        ("Environment Variables", _check_env_vars()),
        ("Storage & Native Runtime", _check_storage_and_native()),
        ("Files & Daemon", _check_services()),
        ("Inference Accelerators", _check_accelerators()),
        ("Network", network_rows),
    ]

    has_failure = False

    if RICH_AVAILABLE:
        for section, rows in all_checks:
            table = Table(
                title=section,
                box=box.SIMPLE_HEAD,
                show_header=True,
                header_style="bold cyan",
            )
            table.add_column("Status", width=4)
            table.add_column("Check", min_width=30)
            table.add_column("Detail", min_width=30)
            for icon, label, detail in rows:
                if icon == _FAIL:
                    has_failure = True
                table.add_row(icon, label, detail)
            _console.print(table)
    else:
        for section, rows in all_checks:
            print(f"\n=== {section} ===")
            for icon, label, detail in rows:
                if icon == _FAIL:
                    has_failure = True
                print(f"  {icon} {label:<40} {detail}")

    if has_failure:
        if RICH_AVAILABLE:
            _console.print("[red]Some checks failed. Review the issues above.[/red]")
        else:
            print("\n❌ Some checks failed.")
        return 1
    if RICH_AVAILABLE:
        _console.print("[green]All checks passed! ✅[/green]")
    else:
        print("\n✅ All checks passed!")
    return 0
