# Curie Presence HUD & Rust Companion Guide

This guide covers Curie's original, Curie-native Presence HUD (`web/presence/`) and zero-dependency **Rust** companion runtime (`presence/`), spanning all four adapted capabilities without Swift or a Python HTTP server:

1. **Wake Word + Local Owner Voice ID** (local wake phrase default `Curie`, 3-phrase enrollment, `0600` owner-only local voiceprint storage, non-owner & media rejection, Push-to-Talk fallback, visible listening indicator, zero cloud audio).
2. **Orb & HUD Presence** (low-resource HUD with 7 states: `idle`, `listening`, `thinking`, `speaking`, `tool_running`, `approval_needed`, `error`, live transcript, reduced-motion support, zero idle GPU/CPU animation burn).
3. **macOS Pilot Computer Control** (native Rust macOS binary binding directly to Apple `ApplicationServices` `AXIsProcessTrusted`, optional screenshot/vision only with explicit consent, action-plan preview bound to Curie's `preview_id` & `payload_hash` approval gates, refusal to type passwords/payment cards/CVV/OTP or into `AXSecureTextField`, Emergency Stop, App Allowlist, Dry-Run mode default ON, append-only Audit Log, authenticated loopback/Tailscale channel).
4. **Optional Free Cloud Fast Lane** (explicit opt-in for NVIDIA Nemotron Free and OpenRouter Free models only, Privacy Router that never sends memory/email/calendar/files/secrets/personal data/tool evidence, active provider disclosure, automatic rate-limit fallback to local models, latency metrics, instant Kill Switch, Curie Vault-only secrets).

> **Default Safety Posture**: All three opt-in feature flags default to **OFF**:
> `wake_listening = false`, `pilot_enabled = false`, `cloud_fast_lane = false`.
> Dry-Run mode defaults to **ON**, and Screenshot/Vision consent defaults to **OFF**.

---

## 1. Building & Running the Rust Presence Binary

Build the zero-dependency Rust binary (~550 KB stripped release binary, ~2–4 MB RSS, zero idle CPU burn):

```bash
cargo build --release --manifest-path presence/Cargo.toml
./presence/target/release/curie-presence --port 8765
```

Or launch via the thin `curie` CLI wrapper:

```bash
curie presence
curie presence --no-open --port 8765
curie presence --companion-url http://127.0.0.1:8010/companion/v1
curie presence --backend-url http://127.0.0.1:8000
curie presence --reduced-motion
```

### Keyboard Shortcuts (Web HUD)

| Shortcut | Action |
| --- | --- |
| `Alt + Space` | Toggle Push-to-Talk (local capture) |
| `Ctrl/Cmd + Shift + .` | Trigger Pilot Emergency Stop |
| `1` – `4` | Switch tabs (Wake & Voice ID, macOS Pilot, Cloud Fast Lane, Adapter & Mac Setup) |
| `R` | Toggle Reduced Motion |
| `?` | Open Keyboard Shortcuts dialog |

---

## 2. Reconciled Companion v1 BFF & Isolated Fallback Contract

`curie-presence` (`presence/src/companion_bff.rs` + `presence/src/http.rs`) and `web/presence/contract_adapter.js` now implement the reconciled **Companion v1** contract (`docs/ultron-adaptations-contract.md` from `curie/ultron-adaptations-gpt`) via a trusted loopback BFF proxy, while preserving the standalone mock/dry-run mode when `--companion-url` is omitted.

### Companion v1 Loopback BFF Security Invariants

1. **Zero Secret Exposure to Browser JS**: `CURIE_VOICE_API_TOKEN` and `CURIE_COMPANION_OWNER_TOKEN` live only in the Rust process environment (never in HTML, JS, URLs, or `localStorage`).
2. **Least-Privilege Header Injection**: `curie-presence` injects `Authorization: Bearer <CURIE_VOICE_API_TOKEN>` on all proxied `/companion/v1/*` calls (including SSE `/events`), and injects `X-Curie-Owner-Token: <CURIE_COMPANION_OWNER_TOKEN>` **only** on owner-scoped routes (`/wake/enroll`, `/pilot/pending`, `/pilot/decide`, `/pilot/next`, `/pilot/result`, `/pilot/reset`, `/casual/stop`).
3. **Browser CSRF Protection**: `GET /api/presence/csrf` mints a per-process CSPRNG nonce (`X-Curie-CSRF`). Every browser `POST`/`DELETE` to `/companion/v1/*` must present a valid `X-Curie-CSRF` header and same-origin loopback `Origin` (if present), or is rejected with `403`.
4. **Wire State Mapping & Monotonic SSE**: Hyphenated wire states (`tool-running`, `approval-needed`) map transparently to HUD states (`tool_running`, `approval_needed`), and named `event: presence` SSE frames enforce monotonic `seq` ordering.
5. **Vault Provider Key Compatibility**: `gateway/src/vault.rs` recognizes both GPT's Vault keys (`fast-lane-nvidia`, `fast-lane-openrouter`) and aliases (`nvidia_nim`, `openrouter`).

### Companion v1 BFF Routes (when `--companion-url` is configured)

| Method & Path | Upstream Auth Injected by Rust BFF | Purpose |
| --- | --- | --- |
| `GET /api/presence/csrf` | None (loopback) | Returns `{ csrf_token, companion_v1_configured }` (never leaks API tokens) |
| `GET /companion/v1/status` | `Bearer` | Fetch live Companion v1 snapshot (`presence`, `wake`, `pilot`, `cloud`) |
| `GET /companion/v1/events` | `Bearer` | Proxy named `event: presence` SSE stream (`{ state, transcript, seq }`) |
| `POST /companion/v1/presence` | `Bearer` + CSRF | Transition presence state (`tool-running`, `approval-needed`, etc.) |
| `DELETE /companion/v1/wake/enroll` | `Bearer` + `Owner` + CSRF | Delete owner voiceprint |
| `GET /companion/v1/pilot/pending` | `Bearer` + `Owner` | Fetch pending Pilot plans with `payload_hash` & `approval_token` |
| `POST /companion/v1/pilot/plans` | `Bearer` + CSRF | Propose Pilot action plan |
| `POST /companion/v1/pilot/decide` | `Bearer` + `Owner` + CSRF | Approve/deny plan (`approval_token`, `screenshot_consent`, `text_consent`) |
| `POST /companion/v1/pilot/stop` | `Bearer` + CSRF | Immediate Pilot Emergency Stop |
| `POST /companion/v1/pilot/reset` | `Bearer` + `Owner` + CSRF | Clear Pilot Emergency Stop |
| `POST /companion/v1/casual/preview` | `Bearer` + CSRF | Preview Privacy Router decision & `public_prompt` |
| `POST /companion/v1/casual` | `Bearer` + CSRF | Execute opt-in free casual turn |
| `POST /companion/v1/casual/stop` | `Bearer` + `Owner` + CSRF | Engage Cloud Fast Lane kill switch |

### Standalone Local / Mock Endpoints (default when `--companion-url` is omitted)

| Method & Path | Purpose | Expected Payload / Notes |
| --- | --- | --- |
| `GET /api/presence/state` | Bootstrap full presence snapshot | `{ runtime, adapterMode, flags, presence, wake, pilot, cloud }` |
| `GET /api/presence/events` | Server-Sent Events stream | JSON envelopes `{ type, timestamp, data }` |
| `POST /api/presence/state/transition` | Update Orb/HUD state | `{ state, statusText?, activeTool?, errorDetail? }` |
| `POST /api/presence/wake/config` | Update wake flag & wake phrase | `{ enabled?, wakePhrase? }` (requires enrollment to enable) |
| `POST /api/presence/wake/enroll` | Record local owner enrollment phrase | `{ phrase, durationMs, qualityScore }` |
| `POST /api/presence/wake/verify` | Record local speaker verification result | `{ speakerType, score, phraseHeard }` |
| `POST /api/presence/wake/reset` | Delete local owner voiceprint | `{}` |
| `POST /api/presence/pilot/config` | Toggle Pilot, Dry-Run, Vision Consent, App Allowlist | `{ enabled?, dryRunMode?, visionConsentEnabled?, appAllowlist? }` |
| `POST /api/presence/pilot/approve` | Approve immutable action preview | `{ plan_id, payload_hash }` (maps to `services/action_previews.py`) |
| `POST /api/presence/pilot/deny` | Deny pending action preview | `{ plan_id }` |
| `POST /api/presence/pilot/emergency-stop` | Engage or clear Pilot Emergency Stop | `{ active, reason? }` |
| `POST /api/presence/pilot/check-input` | Verify text/target against sensitive-input refusal | `{ text, targetRole, targetLabel? }` |
| `POST /api/presence/cloud/config` | Opt-in free cloud fast lane settings | `{ enabled?, selected_providers?, rate_limited? }` (rejects any plaintext API key fields) |
| `POST /api/presence/cloud/kill-switch` | Engage/release Cloud Fast Lane kill switch | `{ active }` |
| `POST /api/presence/cloud/route-preview` | Dry-run privacy router classification | `{ prompt, context_flags }` |

### Canonical Presence States

Internal HUD: `idle`, `listening`, `thinking`, `speaking`, `tool_running`, `approval_needed`, `error`
Companion v1 wire: `idle`, `listening`, `thinking`, `speaking`, `tool-running`, `approval-needed`, `error`.

---

## 3. Manual Setup Required on Yaser's Mac

The Ubuntu server (`yi-server`) **cannot and does not** claim direct control over macOS (`ubuntuDirectControl: false`). On macOS, run the same Rust binary natively (no Swift/Xcode needed):

1. **Authenticated Channel (Tailscale or SSH Loopback Tunnel)**
   - Ensure both your Mac and `yi-server` are on your private Tailscale tailnet (`https://<yi-server>.<tailnet>.ts.net`), or forward the loopback port over SSH (`ssh -L 8000:127.0.0.1:8000 yi-server`).
   - Store your Curie Bearer token in **macOS Keychain**:
     ```bash
     security add-generic-password -U -s ai.curie.companion.channel -a curie-tailscale-bearer-token -w
     ```

2. **Build & Test the Rust Companion Binary on macOS**
   ```bash
   cargo test --manifest-path presence/Cargo.toml
   cargo build --release --manifest-path presence/Cargo.toml
   ./presence/target/release/curie-presence --backend-url https://<yi-server>.<tailnet>.ts.net
   ```

3. **Grant macOS Privacy & Security Permissions**
   - **Microphone**: required for local Wake Word, Voice ID enrollment, and Push-to-Talk. All audio stays strictly local.
   - **Accessibility**: required so `curie-presence` (`AXIsProcessTrusted()`) can inspect/control allowlisted apps.
   - **Screen Recording**: leave **OFF** unless you explicitly opt in to Pilot Screenshot/Vision Consent.

4. **Enroll Owner Voice ID & Verify Pilot in Dry-Run Mode**
   - Enroll 3 short local phrases, verify `~/.curie/presence/voiceprints/owner.vp.json` is `0600`, test rejecting TV/media playback, and confirm Pilot Dry-Run + Emergency Stop (`⌘⇧.`) before enabling live actions.

5. **Optional Free Cloud Fast Lane Vault Secrets**
   - Store free-tier keys only inside Curie's Vault (`services/credential_vault.py` under provider names `fast-lane-nvidia` / `fast-lane-openrouter`, or Infisical via `services/vault_runtime.py`). Never write API keys to plaintext files or browser storage.

---

## 4. Verification Matrix (Ubuntu Host vs. Mac Hardware)

| Capability | Verified on Ubuntu Host | Remaining for Mac Hardware |
| --- | --- | --- |
| Rust `curie-presence` binary (`presence/`): HTTP+SSE, CSP, `0600` voiceprint, Pilot guards, plaintext-key rejection | Compiled & verified (`cargo clippy`, `cargo test`, `cargo build --release`, `pytest`) | `cargo test` & `cargo build --release` on macOS arm64/x86_64 |
| Web HUD (`web/presence/`) 7 states, reduced motion, zero idle rAF | Automated (`node --test tests/frontend/presence_hud.test.mjs`) | Visual check in Safari/Chrome on macOS |
| Wake/Voice ID enrollment UX, media/non-owner rejection, Push-to-Talk UX | Automated mock & dry-run tests | Real macOS CoreAudio capture + local speaker embedding scoring |
| Pilot Accessibility (`AXIsProcessTrusted` / `AXUIElement`) & Keychain lookup | Unit/dry-run guards verified; Linux reports `ubuntuDirectControl=false` | Live `AXIsProcessTrusted()` + Keychain `security` verification on macOS |
| Cloud Fast Lane opt-in default OFF, Privacy Router, Kill Switch, Vault-only policy | Automated Rust, JS, and Python tests | End-to-end live check against GPT's Privacy Router + Vault keys after integration |
