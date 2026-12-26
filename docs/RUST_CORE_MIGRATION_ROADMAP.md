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

### Phase 1 — Native Rust HTTP/WS/SSE Gateway & CLI (`curie-gateway`) — **Implemented (Canary Opt-In)**
- **Implemented in**: `gateway/` (`curie-gateway` binary), `cli/gateway_rust.py`, `curie gateway serve` / `curie gateway dashboard`.
- **Replaces (behind `CURIE_RUST_GATEWAY=true`, default OFF)**: HTTP/SSE admission & proxy layer of `connectors/api.py`, `cli/dashboard.py --once`, and embeds `presence/` in a single binary.
- **Measured on `yi-server` (release build, zero external crates)**:
  - Stripped binary size: **893 KiB** (`gateway/target/release/curie-gateway`)
  - Resident memory (live under load): **3,100 KiB (~3.0 MiB RSS)** vs ~120 MiB FastAPI/uvicorn
  - Live HTTP `/health` latency (100 sequential requests): **p50 = 28 µs**, **p95 = 75 µs**, **30.6 ms** total wall time
  - Native `dashboard --once --json` parsing real 8.2 MB `~/.curie/tasks.json`: **56.1 ms** (**1.17 ms** on fresh dirs)
- **Parity verified**: `cargo test --manifest-path gateway/Cargo.toml` + `pytest tests/test_rust_gateway_parity.py` (constant-time Bearer/`X-Curie-Api-Token` auth, public/webhook path allowlist, UUID idempotency validation/replay/403 cross-owner/409/429/503 admission, `/chat/stream` SSE passthrough, native RFC-6455 WebSocket `/ws/chat` with origin/token/owner-pinning/streaming, binary-safe multipart `/transcribe` & `/analyze-attachment` forwarding, unified Companion v1 loopback BFF with CSRF + server-side voice/owner token injection, and embedded `/api/presence/*` default-OFF flags).
- **Remaining in Phase 1 before default cutover**: 7-day canary soak alongside `connectors/api.py`.

### Phase 2 — Native Rust Connector Runtime (`curie-connectors`) — **Phase 2A + 2B + 2C Implemented**
- **Phase 2A implemented in**: `gateway/src/connectors.rs` + `gateway/src/crypto.rs` (RFC-2104 HMAC-SHA256) mounted inside `curie-gateway`:
  - Constant-time signature verification for **Slack v0** (with 5-minute replay window), **LINE** (`X-Line-Signature`), **Meta/WhatsApp** (`X-Hub-Signature-256`), and **Telegram** (`X-Telegram-Bot-Api-Secret-Token`).
  - Bounded per-conversation FIFO `ConnectorHub` with TTL deduplication, backpressure (`429`), and `/api/gateway/connectors/{ingest,pop,status}` + `/line/webhook`, `/slack/webhook`, `/telegram/webhook`, `/whatsapp/webhook`.
- **Phase 2B implemented in**: `gateway/src/connectors.rs` outbound delivery ledger (`/api/gateway/connectors/outbound/{enqueue,pop,ack,fail}`) with deterministic exponential backoff (`2^attempt`, capped at 300s) and dead-letter queue tracking.
- **Phase 2C implemented in**: `gateway/src/connectors.rs` + `gateway/src/server.rs` (`dispatch_next_outbound` / `POST /api/gateway/connectors/outbound/dispatch`: canonical Telegram/Slack/Discord payload formatting, strict official HTTPS / loopback endpoint allowlist, stdin-fed `curl -K -` zero-argv token delivery, and automatic ack / 429 exponential backoff / dead-letter handling).

### Phase 3 — Native Rust Turn Kernel, Privacy Router & Approval Gate (`curie-kernel`) — **Phase 3A + 3B + 3C + 3D + 3E Implemented**
- **Phase 3A implemented in**: `gateway/src/crypto.rs` (RFC-6234 SHA-256) and `gateway/src/policy.rs` (deterministic Cloud Fast Lane Privacy Router blocking `memory`, `email`, `calendar`, `files`, `secrets`, `personal_data`, `tool_evidence` + immutable owner-bound SHA-256 `ActionPreviewStore` exposed on `/api/gateway/previews` and `/api/presence/cloud/route-preview`).
- **Phase 3B implemented in**: `gateway/src/kernel.rs` (zero-latency deterministic Turn Intent & Risk Recognizer matching `services/trained_voice/action_boundary.py`, secret-redacted per-owner isolated `SessionMemoryStore` wired directly into Python-free `DirectLlmClient` multi-turn chat, and `validate_vault_env_destination` matching `services/vault_runtime.py`).
- **Phase 3C implemented in**: `gateway/src/vault.rs` (pure-Rust FIPS-197 AES-128-CBC + HMAC-SHA256 Fernet v0x80 verify-then-decrypt reader, bit-for-bit interoperable with Python `services/credential_vault.py`, enforcing `0600` permissions and exposing boolean-only key presence at `GET /api/gateway/vault/status?owner_id=...`).
- **Phase 3D implemented in**: `gateway/src/llm.rs` + `gateway/src/server.rs` (`POST /api/gateway/agent/turn` bounded multi-step tool-planning loop: intercepts mutating intents into immutable SHA-256 `ActionPreviewStore` approvals before execution, and runs LLM-proposed read-only commands strictly through `sandbox::run_sandboxed_command`).
- **Phase 3E implemented in**: `gateway/src/infisical.rs` + `gateway/src/server.rs` (pure-Rust Infisical remote vault client matching `services/infisical_store.py`: `0600`/non-symlink private config loading, HTTPS/loopback URL validation, redirect blocking, Universal Auth token refresh, `/api/v4/secrets/*` CRUD, and boolean-only `GET /api/gateway/infisical/status`).

### Phase 4 — Native Rust LLM Client & Tool Executor (`curie-llm`, `curie-tools`) — **Phase 4A + 4B + 4C Implemented**
- **Phase 4A implemented in**: `gateway/src/llm.rs` (`DirectLlmClient` + `ProviderCircuitBreaker`), enabled via `curie gateway serve --llm-url http://127.0.0.1:8080 --llm-model <name>`:
  - Python-free direct OpenAI-compatible client straight to local `llama.cpp` / `strix-llm` (`/v1/chat/completions`), translating both JSON and SSE token streams into Curie's canonical `/chat` and `/chat/stream` protocol with multi-turn owner-isolated memory.
  - Built-in circuit breaker with immediate open on HTTP 429 rate limits and live telemetry at `GET /api/gateway/llm/status`.
- **Phase 4B implemented in**: `gateway/src/sandbox.rs` (shell-free read-only tool sandbox with binary/subcommand allowlist, workspace canonicalization blocking `.env`/`.ssh`/keys/`..`, deterministic timeout kill, 32 KiB output cap, and secret redaction at `POST /api/gateway/tools/exec`) and `gateway/src/scheduler.rs` (pure-Rust 5-field UTC cron parser & `0600`-persisted prompt scheduler at `/api/gateway/cron/{list,add,toggle,remove,due}`).
- **Phase 4C implemented in**: `gateway/src/llm.rs` + `gateway/src/vault.rs` + `gateway/src/server.rs` (`POST /api/gateway/fast-lane/turn`: opt-in Privacy-Gated Free Cloud Fast Lane strictly allowing free NVIDIA Nemotron / OpenRouter `:free` models, reading API keys only from Curie's `0600` Fernet Vault via stdin-passed `curl -K -` with zero argv exposure, blocking all 7 private domains, and falling back automatically to local `DirectLlmClient` on HTTP 429 or transport error).

### Phase 5 — Native Rust macOS Companion Enhancements (Wake DSP + AXUIElement) — **Phase 5A + 5B Implemented**
- **Phase 5A implemented in**: `presence/src/macos.rs` (defense-in-depth `execute_pilot_step_native` enforcing Emergency Stop, sensitive-input refusal, safe app-name validation, App Allowlist, Dry-Run short-circuit, Linux refusal `ubuntu_host_cannot_directly_control_macos`, and macOS `AXIsProcessTrusted()` + `/usr/bin/open -a` without shell interpolation; plus pure-Rust local PCM16 mono VAD & clipping analyzer `analyze_pcm16_frame` with `cloud_audio_sent = false`).
- **Phase 5B implemented in**: `presence/src/voice_dsp.rs` + `presence/src/state.rs` (pure-Rust, zero-dependency local acoustic Voice ID DSP: 12-band Goertzel speech-formant filterbank + spectral flatness + autocorrelation pitch strength + ZCR + RMS -> L2-normalized 16-dim owner voiceprint centroid persisted in `0600` `owner.vp.json`, cosine-similarity owner verification, and broadband TV/media rejection with `cloud_audio_sent = false`).
- **Remaining in Phase 5 (requires macOS hardware)**: Live CoreAudio microphone stream capture (`cpal`), interactive `AXUIElement` tree clicks/typing, and optional lightweight floating WebView (`tao` + `wry`) rendering `web/presence/`.

---

## Rollout & Risk Controls

1. **Strangler-fig pattern, never big-bang**: Each phase ships behind a feature flag (`CURIE_RUST_GATEWAY=1`, `CURIE_RUST_KERNEL=1`, etc.) with instant PM2 rollback to Python until 7 days of clean soak metrics on `yi-server`.
2. **Contract-first parity**: Existing pytest suites remain the acceptance oracle against HTTP/IPC boundaries during transition.
3. **No premature PyTorch rewrite**: Keep `.trained-voice-venv/` and `.transcription-venv/` as isolated, ephemeral worker processes supervised by Rust (`native/api_voice_runtime` + `native/media_transport`).
4. **Zero-downtime workspace isolation**: Keep `presence/` standalone or add new crates cleanly into `native/Cargo.toml` only when updating `native/Cargo.lock` intentionally in a dedicated PR so `--locked` CI jobs stay green.
