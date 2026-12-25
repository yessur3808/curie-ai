# Curie Presence HUD & macOS Companion Guide

This guide covers Curie's original, Curie-native Presence HUD (`web/presence/`, `cli/presence_hud.py`) and macOS SwiftUI Companion (`macos/CurieCompanion/`) spanning all four adapted capabilities:

1. **Wake Word + Local Owner Voice ID** (local wake phrase default `Curie`, 3-phrase enrollment, `0600` owner-only local voiceprint storage, non-owner & media rejection, Push-to-Talk fallback, visible listening indicator, zero cloud audio).
2. **Orb & HUD Presence** (always-on-top low-resource HUD with 7 states: `idle`, `listening`, `thinking`, `speaking`, `tool_running`, `approval_needed`, `error`, live transcript, reduced-motion support, zero idle GPU/CPU animation burn).
3. **macOS Pilot Computer Control** (macOS Companion using Accessibility APIs `AXUIElement`, optional screenshot/vision only with explicit consent, action-plan preview bound to Curie's `preview_id` & `payload_hash` approval gates, refusal to type passwords/payment cards/CVV/OTP or into `AXSecureTextField`, Emergency Stop, App Allowlist, Dry-Run mode default ON, append-only Audit Log, authenticated loopback/Tailscale channel).
4. **Optional Free Cloud Fast Lane** (explicit opt-in for NVIDIA Nemotron Free and OpenRouter Free models only, Privacy Router that never sends memory/email/calendar/files/secrets/personal data/tool evidence, active provider disclosure, automatic rate-limit fallback to local models, latency metrics, instant Kill Switch, Curie Vault-only secrets).

> **Default Safety Posture**: All three opt-in feature flags default to **OFF**:
> `wake_listening = false`, `pilot_enabled = false`, `cloud_fast_lane = false`.
> Dry-Run mode defaults to **ON**, and Screenshot/Vision consent defaults to **OFF**.

---

## 1. Running the Web Presence HUD

Start the local loopback-only Presence HUD from the repository root:

```bash
curie presence
```

Useful flags:

- `curie presence --no-open --port 8765` — Bind `127.0.0.1:8765` without auto-opening a browser.
- `curie presence --mock` — Run with the isolated mock/dry-run adapter (default until GPT's backend contract is merged).
- `curie presence --backend-url http://127.0.0.1:8000` — Proxy through a live loopback or HTTPS Tailscale (`https://<host>.ts.net`) Curie backend.
- `curie presence --reduced-motion` — Start with Reduced Motion forced ON.

### Keyboard Shortcuts (Web HUD)

| Shortcut | Action |
| --- | --- |
| `Alt + Space` | Toggle Push-to-Talk (local capture) |
| `Ctrl/Cmd + Shift + .` | Trigger Pilot Emergency Stop |
| `1` – `4` | Switch tabs (Wake & Voice ID, macOS Pilot, Cloud Fast Lane, Adapter & Mac Setup) |
| `R` | Toggle Reduced Motion |
| `?` | Open Keyboard Shortcuts dialog |

---

## 2. Isolated Backend Integration Contract

Because GPT's backend contract (`docs/ultron-adaptations-contract.md`) was not yet present in this worktree, the frontend and macOS client talk through an isolated adapter (`web/presence/contract_adapter.js`, `cli/presence_hud.py`, `macos/CurieCompanion/Sources/CurieCompanionCore/CurieChannelClient.swift`).

When merging the backend and frontend lanes, wire the backend routes below (or map them inside `web/presence/contract_adapter.js` and `cli/presence_hud.py`):

### HTTP & SSE Endpoints

| Method & Path | Purpose | Expected Payload / Notes |
| --- | --- | --- |
| `GET /api/presence/state` | Bootstrap full presence snapshot | `{ adapterMode, flags, presence, wake, pilot, cloud }` |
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

### SSE Event Names

- `snapshot`
- `presence.state`
- `transcript.delta` / `transcript.final`
- `wake.detected` / `wake.rejected`
- `pilot.plan_proposed` / `pilot.plan_updated` / `pilot.emergency_stop`
- `cloud.disclosure` / `cloud.rate_limit_fallback`

### Canonical State Names

`idle`, `listening`, `thinking`, `speaking`, `tool_running`, `approval_needed`, `error`.

---

## 3. Manual Setup Required on Yaser's Mac

The Ubuntu server (`yi-server`) **cannot and does not** claim direct control over macOS. Complete these steps on your Mac after pulling this branch:

1. **Authenticated Channel (Tailscale or SSH Loopback Tunnel)**
   - Ensure both your Mac and `yi-server` are on your private Tailscale tailnet (`https://<yi-server>.<tailnet>.ts.net`), or forward the loopback API port over SSH (`ssh -L 8000:127.0.0.1:8000 yi-server`).
   - Store your Curie Bearer token in **macOS Keychain** via `CurieChannelClient.saveBearerToken(...)` (service `ai.curie.companion.channel`). Never write tokens into plaintext files.

2. **Build & Test the Swift Companion Package (macOS 14+)**
   ```bash
   cd macos/CurieCompanion
   swift test
   swift run CurieCompanion
   ```
   Or open `macos/CurieCompanion/Package.swift` in Xcode 15+ to sign and run the app bundle.

3. **Grant macOS Privacy & Security Permissions**
   - **Microphone** (*System Settings → Privacy & Security → Microphone*): required for local Wake Word, Voice ID enrollment, and Push-to-Talk. All audio stays strictly local.
   - **Accessibility** (*System Settings → Privacy & Security → Accessibility*): required for macOS Pilot (`AXUIElement`) control of allowlisted apps.
   - **Screen Recording** (*System Settings → Privacy & Security → Screen Recording*): leave **OFF** unless you explicitly opt in to Pilot Screenshot/Vision Consent.

4. **Enroll Owner Voice ID Locally**
   - Open the **Wake & Voice ID** tab in Curie Companion, record the 3 short local phrases, verify your voiceprint file `~/.curie/voiceprints/owner.vp.json` has `0600` permissions, and test rejecting TV/media audio before enabling wake listening.

5. **Verify Pilot in Dry-Run Mode First**
   - Keep **Dry-Run Mode ON** when first testing Pilot plans.
   - Confirm Emergency Stop (`⌘⇧.`) immediately halts pending plans.
   - Confirm attempting to target `AXSecureTextField` or type passwords/card numbers is refused and logged in the Audit Log.

6. **Optional Free Cloud Fast Lane Vault Secrets**
   - Only if you want to opt in to free NVIDIA Nemotron or OpenRouter models for non-private casual turns: store `NVIDIA_API_KEY` or `OPENROUTER_API_KEY` in Curie's existing encrypted Vault (`services/credential_vault.py` / Infisical via `services/vault_runtime.py`). Never place keys in `.env` commits or UI forms.

---

## 4. Verification Matrix (Ubuntu Host vs. Mac Hardware)

| Capability | Verified on Ubuntu Host | Remaining for Mac Hardware |
| --- | --- | --- |
| Web HUD (`web/presence/`) 7 states, reduced motion, zero idle rAF | Automated (`node --test tests/frontend/presence_hud.test.mjs`) | Visual check in Safari/Chrome on macOS display |
| Local Presence server (`cli/presence_hud.py`), CSP, `0600` voiceprint stub, plaintext key rejection | Automated (`pytest tests/test_presence_hud.py`) | Live backend pairing after merging GPT's backend lane |
| Wake/Voice ID enrollment UX, media/non-owner rejection, Push-to-Talk UX | Automated mock & dry-run tests | Real `AVAudioEngine` microphone capture + speaker embedding scoring on Mac |
| Pilot plan preview, Curie approval hash gate, sensitive-input refusal, Emergency Stop, Allowlist, Audit Log | Automated dry-run tests | `swift test` + real `AXIsProcessTrusted()` & `AXUIElement` focus/input verification on macOS 14+ |
| Cloud Fast Lane opt-in default OFF, Privacy Router UI, Kill Switch, Rate-limit fallback, Vault-only policy | Automated JS + Python tests | End-to-end live check against GPT's Privacy Router + Vault keys after integration |
