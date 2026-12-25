"""Bounded benchmark smoke test for Curie's zero-dependency Rust `curie-gateway` binary."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess  # nosec B404
import tempfile
import time
import urllib.request

from cli import gateway_rust


def run_benchmark(requests: int = 100) -> dict[str, object]:
    binary = gateway_rust.resolve_gateway_binary(build_if_missing=True)
    binary_bytes = binary.stat().st_size

    with tempfile.TemporaryDirectory(prefix="curie-gw-bench-") as tmp:
        tmp_path = Path(tmp)
        t_dash0 = time.perf_counter()
        subprocess.run(  # nosec B603
            [
                str(binary),
                "dashboard",
                "--once",
                "--json",
                "--repo-root",
                str(gateway_rust.REPO_ROOT),
                "--curie-dir",
                str(tmp_path),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        dashboard_ms = (time.perf_counter() - t_dash0) * 1000.0

        cmd = gateway_rust.build_gateway_serve_command(
            binary=binary,
            host="127.0.0.1",
            port=0,
            state_dir=tmp_path / "state",
            print_addr=True,
        )
        env = dict(os.environ)
        env.pop("CURIE_API_AUTH_TOKEN", None)
        proc = subprocess.Popen(  # nosec B603
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env
        )
        try:
            first_line = (
                proc.stdout.readline().strip() if proc.stdout is not None else ""
            )
            base_url = first_line.removeprefix("LISTENING ").strip()
            t0 = time.perf_counter()
            for _ in range(max(1, requests)):
                with urllib.request.urlopen(
                    f"{base_url}/health", timeout=3
                ) as resp:  # nosec B310
                    resp.read()
            wall_ms = (time.perf_counter() - t0) * 1000.0
            with urllib.request.urlopen(
                f"{base_url}/metrics", timeout=3
            ) as resp:  # nosec B310
                metrics = json.loads(resp.read().decode("utf-8"))["metrics"]
        finally:
            proc.terminate()
            proc.wait(timeout=3)

    return {
        "binary": str(binary),
        "binary_kib": round(binary_bytes / 1024.0, 1),
        "requests": requests,
        "http_wall_ms": round(wall_ms, 2),
        "latency_avg_us": metrics.get("latency_avg_us"),
        "latency_p50_us": metrics.get("latency_p50_us"),
        "latency_p95_us": metrics.get("latency_p95_us"),
        "rss_kib": metrics.get("rss_kib"),
        "dashboard_once_ms": round(dashboard_ms, 2),
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Benchmark Curie's native Rust gateway binary"
    )
    parser.add_argument("--requests", type=int, default=100)
    args = parser.parse_args()
    print(json.dumps(run_benchmark(requests=args.requests), indent=2))


if __name__ == "__main__":
    main()
