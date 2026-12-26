"""Feature-flagged launcher for Phase 1 Rust `curie-gateway` (HTTP/SSE gateway + native ops dashboard).

Strangler-fig canary flag:
  - `CURIE_RUST_GATEWAY` defaults to OFF (`false`).
  - Explicit `curie gateway serve` or `curie gateway dashboard` invokes the compiled
    668 KB Rust binary directly.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess  # nosec B404

from cli.presence_hud import WEB_PRESENCE_DIR, _validate_backend_url

REPO_ROOT = Path(__file__).resolve().parent.parent
GATEWAY_CRATE_DIR = REPO_ROOT / "gateway"


def rust_gateway_enabled() -> bool:
    """Return True only when the operator explicitly opts in via CURIE_RUST_GATEWAY."""
    return os.getenv("CURIE_RUST_GATEWAY", "false").strip().casefold() in {
        "1",
        "true",
        "yes",
        "on",
    }


def resolve_gateway_binary(*, build_if_missing: bool = True) -> Path:
    release_bin = GATEWAY_CRATE_DIR / "target" / "release" / "curie-gateway"
    debug_bin = GATEWAY_CRATE_DIR / "target" / "debug" / "curie-gateway"
    for candidate in (release_bin, debug_bin):
        if candidate.is_file():
            return candidate

    on_path = shutil.which("curie-gateway")
    if on_path:
        return Path(on_path)

    if not build_if_missing:
        raise FileNotFoundError(
            "Rust `curie-gateway` binary not found. Run: cargo build --release --manifest-path gateway/Cargo.toml"
        )

    cargo = shutil.which("cargo") or str(Path.home() / ".cargo" / "bin" / "cargo")
    subprocess.run(  # nosec B603
        [
            cargo,
            "build",
            "--release",
            "--manifest-path",
            str(GATEWAY_CRATE_DIR / "Cargo.toml"),
        ],
        check=True,
    )
    return release_bin


def build_gateway_serve_command(
    *,
    binary: Path,
    host: str = "127.0.0.1",
    port: int = 8000,
    upstream_url: str | None = None,
    llm_url: str | None = None,
    llm_model: str | None = None,
    companion_url: str | None = None,
    state_dir: Path | None = None,
    max_inflight: int = 32,
    max_per_owner: int = 4,
    reduced_motion: bool = False,
    print_addr: bool = False,
) -> list[str]:
    validated_upstream = _validate_backend_url(upstream_url)
    validated_llm = _validate_backend_url(llm_url)
    validated_companion = _validate_backend_url(companion_url)
    cmd = [
        str(binary),
        "serve",
        "--host",
        host,
        "--port",
        str(max(0, int(port))),
        "--web-dir",
        str(WEB_PRESENCE_DIR),
        "--max-inflight",
        str(max(1, int(max_inflight))),
        "--max-per-owner",
        str(max(1, int(max_per_owner))),
    ]
    if state_dir is not None:
        cmd.extend(["--state-dir", str(state_dir)])
    if validated_upstream:
        cmd.extend(["--upstream-url", validated_upstream])
    if validated_llm:
        cmd.extend(["--llm-url", validated_llm])
    if llm_model:
        cmd.extend(["--llm-model", llm_model])
    if validated_companion:
        cmd.extend(["--companion-url", validated_companion])
    if reduced_motion:
        cmd.append("--reduced-motion")
    if print_addr:
        cmd.append("--print-addr")
    return cmd


def run_gateway_dashboard(*, as_json: bool = False) -> int:
    binary = resolve_gateway_binary(build_if_missing=True)
    cmd = [
        str(binary),
        "dashboard",
        "--once",
        "--repo-root",
        str(REPO_ROOT),
    ]
    if as_json:
        cmd.append("--json")
    completed = subprocess.run(cmd, check=False)  # nosec B603
    return int(completed.returncode)


def run_gateway_serve(
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    upstream_url: str | None = None,
    llm_url: str | None = None,
    llm_model: str | None = None,
    companion_url: str | None = None,
    max_inflight: int = 32,
    max_per_owner: int = 4,
    reduced_motion: bool = False,
) -> int:
    binary = resolve_gateway_binary(build_if_missing=True)
    cmd = build_gateway_serve_command(
        binary=binary,
        host=host,
        port=port,
        upstream_url=upstream_url,
        llm_url=llm_url,
        llm_model=llm_model,
        companion_url=companion_url,
        max_inflight=max_inflight,
        max_per_owner=max_per_owner,
        reduced_motion=reduced_motion,
    )
    proc = subprocess.Popen(cmd)  # nosec B603
    try:
        return int(proc.wait())
    except KeyboardInterrupt:
        proc.terminate()
        proc.wait(timeout=3)
        return 0
