"""Thin CLI launcher for Curie's zero-dependency Rust `curie-presence` binary.

The HTTP/1.1 + SSE server, safety guards, local `0600` voiceprint store, and
cross-platform companion runtime live in `presence/` (compiled Rust, ~550 KB
release binary, zero Python server overhead).
"""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess  # nosec B404
from urllib.parse import urlsplit
import webbrowser

REPO_ROOT = Path(__file__).resolve().parent.parent
PRESENCE_CRATE_DIR = REPO_ROOT / "presence"
WEB_PRESENCE_DIR = REPO_ROOT / "web" / "presence"


def _validate_backend_url(url: str | None) -> str | None:
    if not url:
        return None
    raw = str(url).strip().rstrip("/")
    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("backend_url must be an http:// or https:// URL")
    host = parsed.hostname.casefold()
    is_loopback = host in {"127.0.0.1", "localhost", "::1"}
    is_tailscale = host.endswith(".ts.net") or host.startswith("100.")
    if not (is_loopback or (parsed.scheme == "https" and is_tailscale)):
        raise ValueError(
            "backend_url must target loopback (127.0.0.1/localhost) or HTTPS Tailscale (*.ts.net / 100.x)"
        )
    return raw


def resolve_presence_binary(*, build_if_missing: bool = True) -> Path:
    """Locate the compiled Rust `curie-presence` binary, building it if needed."""
    release_bin = PRESENCE_CRATE_DIR / "target" / "release" / "curie-presence"
    debug_bin = PRESENCE_CRATE_DIR / "target" / "debug" / "curie-presence"
    for candidate in (release_bin, debug_bin):
        if candidate.is_file():
            return candidate

    on_path = shutil.which("curie-presence")
    if on_path:
        return Path(on_path)

    if not build_if_missing:
        raise FileNotFoundError(
            "Rust `curie-presence` binary not found. Run: cargo build --release --manifest-path presence/Cargo.toml"
        )

    cargo = shutil.which("cargo") or str(Path.home() / ".cargo" / "bin" / "cargo")
    subprocess.run(  # nosec B603
        [
            cargo,
            "build",
            "--release",
            "--manifest-path",
            str(PRESENCE_CRATE_DIR / "Cargo.toml"),
        ],
        check=True,
    )
    return release_bin


def build_presence_command(
    *,
    binary: Path,
    port: int = 0,
    backend_url: str | None = None,
    companion_url: str | None = None,
    state_dir: Path | None = None,
    reduced_motion: bool = False,
    print_addr: bool = False,
) -> list[str]:
    validated_backend = _validate_backend_url(backend_url)
    validated_companion = _validate_backend_url(companion_url)
    cmd = [
        str(binary),
        "--port",
        str(max(0, int(port))),
        "--web-dir",
        str(WEB_PRESENCE_DIR),
    ]
    if state_dir is not None:
        cmd.extend(["--state-dir", str(state_dir)])
    if validated_backend:
        cmd.extend(["--backend-url", validated_backend])
    if validated_companion:
        cmd.extend(["--companion-url", validated_companion])
    if reduced_motion:
        cmd.append("--reduced-motion")
    if print_addr:
        cmd.append("--print-addr")
    return cmd


def show_presence(
    *,
    port: int = 0,
    backend_url: str | None = None,
    companion_url: str | None = None,
    open_browser: bool = True,
    reduced_motion: bool = False,
) -> None:
    """Launch the compiled Rust `curie-presence` server until Ctrl-C."""
    binary = resolve_presence_binary(build_if_missing=True)
    cmd = build_presence_command(
        binary=binary,
        port=port,
        backend_url=backend_url,
        companion_url=companion_url,
        reduced_motion=reduced_motion,
        print_addr=True,
    )
    proc = subprocess.Popen(  # nosec B603
        cmd,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        first_line = proc.stdout.readline().strip() if proc.stdout is not None else ""
        if first_line.startswith("LISTENING "):
            url = first_line.removeprefix("LISTENING ").strip()
            print(
                f"Curie Presence HUD (Rust runtime: {binary.name}) listening at {url}\n"
                "Feature flags default OFF: wake_listening=false, pilot_enabled=false, cloud_fast_lane=false.\n"
                "Press Ctrl-C to stop."
            )
            if open_browser:
                webbrowser.open(url)
        proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        proc.wait(timeout=3)


if __name__ == "__main__":  # pragma: no cover
    show_presence(open_browser=False)
