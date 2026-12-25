# Curie companion v1

Use the existing trained voice bridge on **one primary process**. The base URL is
`http://127.0.0.1:8010/companion/v1` through a Mac SSH local forward over
Tailscale (or authenticated HTTPS Tailscale Serve). Send
`Authorization: Bearer <CURIE_VOICE_API_TOKEN>` on every request, including SSE.
No query credentials. The bridge binds one configured `CURIE_COMPANION_OWNER` to
the token. Use that same `user_id` on existing `/chat`, `/chat-voice-stream`,
`/transcribe`, and `/speak` requests. Owner operations additionally require
`X-Curie-Owner-Token`, a distinct secret from Keychain matching
`CURIE_COMPANION_OWNER_TOKEN`. Never give it to a model.
All paths below are relative to the base. JSON unless specified.

## Presence

* GET `/status` returns `{"version":1,"presence":{"seq":0,"state":"idle","transcript":""},"wake":{"enabled":false,"phrase":"Curie","aliases":[],"enrolled":false,"samples":0,"required":3,"push_to_talk":true,"backend":"unconfigured","challenge_mode":"short"},"pilot":{"enabled":false,"stopped":false,"apps":[],"text_entry_enabled":false,"text_apps":[],"pending_count":0,"active_plan_id":null},"cloud":{"enabled":false,"providers":["nvidia","openrouter"],"models":{"nvidia":"...","openrouter":"..."},"cooldowns":{"nvidia":0,"openrouter":0},"metrics":{"nvidia":{...},"openrouter":{...},"local":{...}}}}`.
* GET `/events` is `text/event-stream`. Each `event: presence` carries a complete
  presence object in `data:`. First frame is current state. Replace by `seq`
  within a connection. Reconnect with backoff. States are `idle`, `listening`,
  `thinking`, `speaking`, `tool-running`, `approval-needed`, `error`.
  Coalescing is allowed. Display capture locally immediately, even offline.
* POST `/presence` with `{"state":"listening","transcript":""}` for mic
  or playback transitions. Client states are `idle`/`listening`/`speaking`/`error`.
  Return to `idle` on stop. Expected 4xx rejections (such as playback suppression)
  return to `idle` rather than latching `error`. Presence is advisory and confers
  no authority.

## Wake and Voice ID

* Default off. Use local VAD, macOS VoiceProcessingIO AEC when available, and
  suppress playback and system/loopback sources. The bridge also suppresses wake
  automatically during its own recent TTS output window (`CURIE_WAKE_TTS_COOLDOWN_SECONDS`).
* Local speaker backends (no cloud audio, no downloads, no pickle):
  * `chatterbox-ve`: reuses Curie's already-installed local `ve.safetensors`
    (default threshold `0.82`, calibrated for 256-dim GE2E embeddings).
  * `onnxruntime`: runs standard 80-bin Kaldi-fbank ONNX speaker models
    (WeSpeaker / ECAPA-TDNN / 3D-Speaker) directly via already-installed
    `onnxruntime` (default threshold `0.65`, no `sherpa-onnx` required).
  * `sherpa-onnx`: optional when `sherpa_onnx` is installed.
* Verification uses centroid similarity plus a per-sample floor, and optional
  imposter-cohort margin scoring (`CURIE_SPEAKER_COHORT_PATH` + `CURIE_SPEAKER_MARGIN`).
* POST `/wake/enroll` (owner) three times with different short spoken phrases.
  DELETE `/wake/enroll` (owner) clears enrollment. Both return the wake object.
* POST `/wake/check` with a short clip starting with the configured wake phrase
  (optional leading `hey`/`ok` prefix and explicit `CURIE_WAKE_ALIASES`).
  * `CURIE_WAKE_CHALLENGE=short` (default): returns
    `{"accepted":false,"challenge":"...","challenge_id":"..."}` (3 ASR-distinct
    words, 1-edit tolerance on >=5-letter words). Stray noise triggering
    `/wake/check` does not clobber an active `challenge_id`.
  * `CURIE_WAKE_CHALLENGE=strict`: 5 exact words.
  * `CURIE_WAKE_CHALLENGE=off`: returns `{"accepted":true}` directly for
    hands-free voice turns (still zero Pilot/action authority).
  * POST a fresh clip repeating the challenge to `/wake/verify` (optional
    `challenge_id` form field) within 30 seconds. An in-memory acoustic+transcript
    fingerprint cache rejects exact recording replays for 10 minutes without
    storing raw audio.
* Keep push-to-talk via existing `/transcribe` available independently of wake.
* All three uploads use multipart `file` (16 kHz mono PCM16 WAV, 1–8 s),
  `source=microphone`, `playback_active=false`, optional `challenge_id`. No
  continuous stream. Short-lived WAV handoff files live inside private `0700`
  `ASSISTANT_STATE_DIR/tmp` and are unlinked on return.

## Pilot

* POST `/pilot/plans` with
  `{"dry_run":true,"steps":[{"app":"com.apple.TextEdit","action":"focus"},{"app":"com.apple.TextEdit","action":"press","target":"Save..."}]}`.
  Actions are:
  * `focus` (no target/text)
  * `press` (exact AX button title; permits standard macOS labels like `Don't Save`,
    `Save As...`, `100%`, `Re-open`, while rejecting control chars and secret/card patterns)
  * `screenshot` (no target/text, one local window only, requires `screenshot_consent:true`)
  * `type` (opt-in non-sensitive text entry; default **disabled** behind
    `CURIE_PILOT_TEXT_ENTRY_ENABLED=false` and separate `CURIE_PILOT_TEXT_APPS`
    allowlist; requires `text_consent:true` on `/pilot/decide`; hard-refuses
    Luhn cards, CVV, OTP/MFA, passwords, tokens, private keys, and control chars
    on both server and Mac `AXSecureTextField` checks; exact text is bound in
    `payload_hash`).
  Default `dry_run` true. Response contains `id`, `payload_hash`, `expires_at`,
  `steps`, `dry_run`, `status` (`dry-run` or `approval-needed`) and, only for
  live previews, `approval_token`. Display all exact steps. Dry runs end here.
* POST `/pilot/decide` (owner) with
  `{"id":"...","payload_hash":"...","approval_token":"...","approve":true,"screenshot_consent":false,"text_consent":false}`.
  Only a fresh `{"status":"authorized","id":"...","payload_hash":"...","steps":[...],"expires_at":"..."}`
  permits local AX execution, issuing a fresh execution lease (default 60s,
  separate from the 2-minute preview review window). Denial returns `rejected`
  and keeps presence in `approval-needed` if other pending plans remain.
  Never retry a lost approval or execute a cached response.
* Before **each** step POST `/pilot/next` (owner) with `{"id":"...","index":0}`
  (zero based). Execute only its returned `step` while locally armed.
  POST `/pilot/result` (owner) with `{"id":"...","outcome":"completed"}`
  or `failed`/`stopped`. POST `/pilot/stop` (no body required) latches emergency
  stop; POST `/pilot/reset` (owner) re-arms without reviving old plans.
  Local stop must interrupt immediately even without connectivity. All
  timeouts/errors fail closed. Recheck local allowlist, frontmost PID, AX
  role (`AXSecureTextField` refusal), and unique title. Prefer
  `AXUIElementSetAttributeValue(kAXValueAttribute)` over synthetic keystrokes.
  Require separate local consent for screenshots. Never upload images. Ubuntu
  only authorizes, never operates the Mac.

## Casual fast lane

POST `/casual` with `{"message":"Explain photosynthesis","provider":"openrouter","opt_in":true}`.
Provider is `nvidia` or `openrouter`. Default `opt_in` false. Decoupled from
`CURIE_REMOTE_MODELS_ENABLED` so enabling the fast lane cannot unlock other
remote providers (`qwen`/`zai`) for private Curie chats. Display provider,
selected free model, and exact `public_prompt` and get explicit consent before
sending. No history, files, tools, identity or other fields accepted.

Privacy routing uses a fail-closed 3-tier gate:
1. **Tier 0 (Deterministic Block):** rejects secrets, Luhn cards, emails, URLs,
   file paths, digits >=4, multiline/long text, control/zero-width chars, and
   personal/private domain cues (`my`, `remember`, `email`, `calendar`, `file`,
   `bank`, `schwab`, `pilot`, etc.).
2. **Tier 1 (Public Constants + Bounded Templates):** matches safe casual
   greetings/jokes/riddles and strictly bounded general-knowledge templates
   (`what is`, `explain`, `define`, `who invented`, `capital of`, themed haiku/facts/jokes),
   rewriting them into clean canonical `public_prompt` strings.
3. **Tier 2 (Optional Local Embedding Gate, default off `CURIE_FAST_LANE_SEMANTIC_GATE=false`):**
   uses Curie's local `embed_text_local` against public vs. private centroids
   and abstains to local whenever uncertain.

Only allowlisted free-only models (`FREE_MODEL_ALLOWLIST` in
[fast_lane.py](../llm/fast_lane.py)) may be selected. Reasoning `<think>` blocks
are stripped and empty reasoning-starved completions fall back cleanly to local.
HTTP `429`/`402` triggers a per-provider cooldown circuit breaker (honoring
`Retry-After`) so subsequent turns fall back locally in 0 ms. Response:
`{"text":"...","routing":{"provider":"local","requested":"openrouter","model":"local","reason":"disabled","latency_ms":12,"cloud_ms":0,"attempted":false,"cooldown":false}}`.

POST `/casual/preview` returns `requested`, `provider`, `model`, `reason`, and
`public_prompt` (null when local) without reading keys or calling a model.
POST `/casual/stop` (owner) creates `fast-lane.off` in `ASSISTANT_STATE_DIR`
until removed by the operator.

## Adapter handoff

Use these paths in place of provisional `/api/presence/*` mock paths.
Keep all credentials in a trusted native client or authenticated loopback
proxy (`cli/presence_hud.py` acting as a BFF proxy for browser HUDs so
`Authorization` never enters browser JS, URLs, or `localStorage`, with CSRF
origin/nonce checks on POSTs). Native `EventSource` cannot set bearer headers.
On macOS, store `CURIE_VOICE_API_TOKEN` and `CURIE_COMPANION_OWNER_TOKEN` in
separate Keychain items (optionally gating the owner token with Touch ID via
`SecAccessControl`). Subscribe to the named `presence` event, replace partial
text instead of appending it, and distinguish authenticated status from dry-run
fixtures. No network failure or mock approval may cause AX execution. Settings
are controlled by the server operator; a HUD toggle cannot enable a disabled
service.

Map `tool-running` and `approval-needed` to underscore variants if the client
uses those internally. Map `id` to `previewId`, `payload_hash` to `payloadHash`,
`app` to a bundle ID and `target` to an exact AX UI label. The server accepts
1–8 steps. Only use native Accessibility on the paired Mac (behind a testable
`AccessibilityDriver` protocol with a simulated driver for CI). A missing
permission, ambiguous target, changed app, `AXSecureTextField` or unexpected
dialog must abort the plan.

GET `/pilot/pending` (owner) returns `{"plans":[...]}` with live preview
objects. Fetch on connect and on `approval-needed`, including when a trusted
agent proposes steps with the registry's `mac_pilot_preview` tool. This tool
uses the same plan schema, defaults to dry-run, returns clean status messages
on policy refusals, and only submits previews to the primary loopback bridge.
It never returns approval tokens to the agent. No free-form chat execution path
is registered. Four pending plans and one authorized plan maximum. Review
within two minutes of creation; authorized execution leases expire after
`CURIE_PILOT_EXECUTION_LEASE_SECONDS` (default 60s). Stop, reset, external
`pilot.stopped`, and bridge restart invalidate plans. A reported outcome is a
client claim. The audit repository distinguishes release from client report.

The server enforces a 270000-byte streaming cap on POST bodies (compatible with
both `Content-Length` and chunked/HTTP/2 bodyless control requests such as
`/pilot/stop`). Handle 401 for missing bridge authentication, 403 for disabled
features or policy refusal, 409 for stale or out-of-order state, 413 for size,
422 for invalid or sensitive data, 429 for busy and 503 for unavailable
dependencies. If the local fallback also fails, `/casual` returns 503 with empty
text and the routing disclosure. A 503 or lost response never implies that
retrying an AX step is safe. The SSE stream uses a 25-second idle comment, no
polling or history. Completed transcripts expire after 15 seconds, other stale
states after 120 seconds. Show local recording and playback independently of
network state. Honor Reduce Motion, pause animations while idle, and avoid
polling or display-refresh timers in the idle HUD.

## Integration after both lanes report

1. Integrate both commits in a separate checkout, keeping the existing Mac
   widget intact. Run the backend tests and the client contract checks.
   Reconcile `cli/presence_hud.py` (BFF proxy) and `CurieChannelClient.swift`
   against `/companion/v1/*` before allowing any live behavior. Keep mock mode
   visibly distinct. This branch does not change a running process.
2. Apply non-secret values from [the example](../deploy/companion.env.example)
   to the primary trained-voice process only. Keep it on 127.0.0.1, one worker,
   no load balancing or failover for these routes. Use the existing internal
   owner ID, a private `ASSISTANT_STATE_DIR` outside the checkout, and the
   existing voice and inference settings. Inject independent strong
   `CURIE_VOICE_API_TOKEN` and `CURIE_COMPANION_OWNER_TOKEN` values via the
   existing vault runtime. Configure all other bridge callers to authenticate
   too. Do not store either token in shell history or dotenv files. Leave the
   owner token out of agent processes. Companion routes fail closed without a
   configured owner and voice token.
3. For agent proposals and emergency stop, share only the owner ID, state
   directory, Pilot flag, primary bridge port and vault-injected voice token
   with the local agent. Use the same private approval/audit repository.
   Validate with SQLite in an isolated state directory before activation.
   The stop tool and endpoint create `pilot.stopped` there. After an explicit
   reset, submit a fresh plan. An already released action cannot be recalled.
4. On the Mac, use the paired Keychain entries and a trusted local client.
   With existing SSH access over Tailscale, forward the bridge using
   `ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8010:127.0.0.1:8010 yi-server`.
   Check host identity. Do not bind a public listener. Test status, SSE and
   push-to-talk first. Grant Microphone only for capture, Accessibility only
   for live Pilot and Screen Recording only for a separately consented local
   window capture. Verify denial, unplugged network, emergency hotkey, app
   switch, repeated approval, harmless dry run, `AXSecureTextField` refusal,
   and idle resource use on the actual Mac. Check local stop before any live
   test.
5. Wake works out-of-the-box with Curie's local `ve.safetensors` by setting
   `CURIE_SPEAKER_BACKEND=chatterbox-ve` (or pointing `CURIE_SPEAKER_MODEL` to
   `ve.safetensors` or a WeSpeaker/ECAPA-TDNN `.onnx` model run via
   already-installed `onnxruntime`). No on-demand model downloads. Enroll three
   different phrases of at least three words and calibrate threshold/cohort
   margin with the actual mic and model (default `0.82` for `chatterbox-ve`,
   `0.65` for ONNX). Re-enroll after changing models. Only normalized vectors
   and phrase digests persist in the owner's hashed `0600` file in
   `voiceprints/` (`0700`). Voice ID never grants Pilot approval. No wake clip
   enters a cloud request.
6. To test the optional cloud fast lane later, check provider terms and a
   free-only account first. Keep it disabled if cost cannot be guaranteed. Use
   Curie's encrypted credential store or Infisical through
   `services.credential_vault.put_credential` for that owner, provider
   `fast-lane-nvidia` or `fast-lane-openrouter`, with fields `api_key` (from
   secret input) and `free_only` (boolean true). Never put provider keys in any
   plaintext file. No paid models, alternate endpoints or redirects. Keep
   `CURIE_REMOTE_MODELS_ENABLED=false` unless separately desired; the fast lane
   is gated independently by `CURIE_FAST_LANE_ENABLED=true` and explicit
   per-turn `opt_in=true`. The kill file is `fast-lane.off` in
   `ASSISTANT_STATE_DIR`. Preserve normal local chat, memory and proactive
   paths unchanged.
