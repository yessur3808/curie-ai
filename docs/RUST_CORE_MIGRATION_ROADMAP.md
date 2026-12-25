# Curie Core: Phased Python-to-Rust Migration Roadmap

Curie AI already runs **7 production Rust kernels** under `native/` (`memory_kernel`, `media_transport`, `api_voice_runtime`, `connector_gateway`, `device_resolver`, `task_engine`, `runtime_kernel`) plus the zero-dependency Rust Presence binary under `presence/` (`curie-presence`, ~550 KB stripped release binary).

This roadmap scopes how to retire the remaining Python runtime (`main.py`, `connectors/`, `agent/`, `services/`, `llm/`) in disciplined, parity-gated phases—maximizing latency, memory, and reliability wins without breaking live Telegram/Discord/Slack/API behavior or rewriting PyTorch/Chatterbox weights.

---

## Target Architecture (End State)

```
┌─────────────────────────────────────────────────────────────────────────┐
│                    curie-core (single Rust binary)                      │
│  ┌──────────────┐  ┌───────────────┐  ┌──────────────┐  ┌────────────┐ │
│  │ HTTP/WS/SSE  │  │ Connectors    │  │ Turn Kernel  │  │ Scheduler  │ │
│  │ API + HUD    │  │ TG/DC/Slack   │  │ Router/Tools │  │ & Cron     │ │
│  └──────┬───────┘  └───────┬───────┘  └──────┬───────┘  └─────┬──────┘ │
│         └──────────────────┴─────────────────┴────────────────┘        │
│                                  │                                      │
│  ┌───────────────────────────────┴────────────────────────────────────┐ │
│  │ Existing Rust Crates (native/ + presence/)                         │ │
│  │ memory_kernel · runtime_kernel · task_engine · connector_gateway   │ │
│  │ api_voice_runtime · media_transport · device_resolver · presence   │ │
│  └───────────────────────────────┬────────────────────────────────────┘ │
└──────────────────────────────────┼──────────────────────────────────────┘
                                   │ Local IPC / HTTP (127.0.0.1)
              ┌────────────────────┴────────────────────┐
              ▼                                         ▼
  ┌────────────────────────┐              ┌──────────────────────────────┐
  │ llama.cpp / strix-llm  │              │ Isolated Python Speech Sidecar│
  │ (native C++/Rust LLM)  │              │ (.trained-voice-venv ONLY:   │
  └────────────────────────┘              │  Chatterbox LoRA + Whisper)  │
                                          └──────────────────────────────┘
```

### Why keep a tiny isolated speech sidecar?
- Local LLM inference is **already native** (`llama.cpp` / `strix-llm`).
- Only `services/trained_voice/` depends on PyTorch/Chatterbox LoRA (`4.4–5.6 GiB` transient worker). Keeping it as an on-demand spawned sidecar (already isolated in `.trained-voice-venv/`) lets **100% of always-on Curie processes run in pure Rust** (~15–30 MB idle RSS instead of 300–600 MB across Python workers) with zero PyTorch FFI fragility.

---

## Phase Plan & Gates

### Phase 0 — Completed Foundation (Done)
- 7 PyO3 Rust kernels in `native/` with parity & CI checks.
- Zero-dependency Rust Presence HUD & companion binary in `presence/` (`curie-presence`, 553 KB, 0 external deps).

### Phase 1 — Native Rust HTTP/WS/SSE Gateway & CLI (`curie-gateway`)
- **Replaces**: `connectors/api.py` (1,338 lines), `cli/dashboard.py`, `cli/main.py` hot commands.
- **Reuses directly**: `native/api_voice_runtime`, `native/runtime_kernel`, `presence/`.
- **Tech**: `tokio` + `axum` (or `hyper`), native SQLite (`rusqlite`), native SSE/WS streaming directly to `llama.cpp` / `strix-llm`.
- **Expected impact**:
  - Resident gateway RSS: ~120 MB (uvicorn/FastAPI) → **< 15 MB**.
  - Request admission / auth / streaming overhead: **5–10× lower p95 latency**.
  - Eliminates Python GIL contention during concurrent WS + SSE + voice streaming.
- **Parity gate**: Replay existing `tests/test_api_*.py` HTTP/WS contract suite against `curie-gateway` on a canary port before swapping PM2.

### Phase 2 — Native Rust Connector Runtime (`curie-connectors`)
- **Replaces**: `connectors/telegram.py` (57 KB), `connectors/discord_bot.py`, `connectors/slack_bot.py`, `connectors/whatsapp.py`, `connectors/signal.py`, `connectors/lifecycle.py`.
- **Reuses directly**: `native/connector_gateway`, `native/media_transport`.
- **Why high value**: Long-lived async polling/websocket connectors are I/O-bound and run 24/7; Rust async tasks consume kilobytes per connection and handle backpressure/cancellation deterministically.
- **Parity gate**: Shadow-mode ingress comparison using `native/connector_gateway` ordering/dedup tests + live dry-run webhook corpus.

### Phase 3 — Native Rust Turn Kernel, Privacy Router & Approval Gate (`curie-kernel`)
- **Replaces**: `agent/kernel/*`, `agent/orchestration/turn_pipeline.py`, `agent/orchestration/routing_service.py`, `agent/intent_router.py`, `services/action_previews.py`, `services/credential_vault.py`, `services/vault_runtime.py`.
- **Reuses directly**: `native/memory_kernel`, `native/device_resolver`, `native/task_engine`, `presence/src/guards.rs`.
- **Security win**: Memory isolation, Fernet/AES-GCM Vault decryption, immutable action-preview hash binding, and Cloud Fast Lane Privacy Router enforcement move into strongly-typed, compile-time-checked Rust with zero `eval`/dynamic-import surface.
- **Parity gate**: Bit-for-bit pass on `tests/test_phase*.py`, `tests/test_dashboard_action_boundary.py`, `tests/test_action_previews.py`, and security regression suites.

### Phase 4 — Native Rust LLM Client & Tool Executor (`curie-llm`, `curie-tools`)
- **Replaces**: `llm/manager.py`, `agent/tooling/*`, `services/proactive_*`, `services/cron_runner.py`.
- **Direct benefits**:
  - Streaming SSE client straight to local `llama.cpp` / `strix-llm` and opt-in free NVIDIA Nemotron / OpenRouter endpoints (with native circuit breaker, token counter, and automatic rate-limit fallback).
  - Bounded process sandboxing for shell/git/browser tools with deterministic timeouts and `rlimit`/cgroup memory caps.
- **Parity gate**: Run `curie-evaluate` (`evaluation/release.py`) golden conversation & tool-calling benchmarks comparing Python vs. Rust outputs.

### Phase 5 — Native Rust macOS Companion Enhancements (Wake DSP + AXUIElement)
- **Extends**: `presence/` into a single cross-platform binary with `#[cfg(target_os = "macos")]` feature flags:
  - `cpal` / CoreAudio local microphone capture + local ONNX/VAD wake-word & speaker-embedding verification (zero cloud audio).
  - Direct `ApplicationServices` (`AXUIElement`) action executor gated by `presence/src/guards.rs` + macOS Keychain (`Security.framework`).
  - Optional lightweight native webview (`tao` + `wry`) for an always-on-top floating macOS Orb window rendering `web/presence/` at zero idle GPU/CPU cost.

---

## Rollout & Risk Controls

1. **Strangler-fig pattern, never big-bang**: Each phase ships behind a feature flag (`CURIE_RUST_GATEWAY=1`, `CURIE_RUST_KERNEL=1`, etc.) with instant PM2 rollback to Python until 7 days of clean soak metrics on `yi-server`.
2. **Contract-first parity**: Existing pytest suites remain the acceptance oracle against HTTP/IPC boundaries during transition.
3. **No premature PyTorch rewrite**: Keep `.trained-voice-venv/` and `.transcription-venv/` as isolated, ephemeral worker processes supervised by Rust (`native/api_voice_runtime` + `native/media_transport`).
4. **Zero-downtime workspace isolation**: Keep `presence/` standalone or add new crates cleanly into `native/Cargo.toml` only when updating `native/Cargo.lock` intentionally in a dedicated PR so `--locked` CI jobs stay green.
