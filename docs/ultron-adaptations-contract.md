# Curie companion v1

Use the existing trained voice bridge on **one primary process**. The base URL is
`http://127.0.0.1:8010/companion/v1` through a Mac SSH local forward over
Tailscale. Send `Authorization: Bearer <CURIE_VOICE_API_TOKEN>` on every request,
including SSE. No query credentials. The bridge binds one configured
`CURIE_COMPANION_OWNER` to the token. Use that same user_id on existing
`/chat`, `/chat-voice-stream`, `/transcribe`, and `/speak` requests.
Owner operations additionally require `X-Curie-Owner-Token`, a distinct secret
from Keychain matching `CURIE_COMPANION_OWNER_TOKEN`. Never give it to a model.
All paths below are relative to the base. JSON unless specified.

## Presence

* GET `/status` returns `{"version":1,"presence":{"seq":0,"state":"idle","transcript":""},"wake":{"enabled":false,"phrase":"Curie","enrolled":false,"samples":0,"required":3,"push_to_talk":true},"pilot":{"enabled":false,"stopped":false,"apps":[]},"cloud":{"enabled":false,"providers":["nvidia","openrouter"]}}`.
* GET `/events` is text/event-stream. Each `event: presence` carries a complete
  presence object in `data:`. First frame is current state. Replace by seq
  within a connection. Reconnect with backoff. States are `idle`, `listening`,
  `thinking`, `speaking`, `tool-running`, `approval-needed`, `error`.
  Coalescing is allowed. Display capture locally immediately, even offline.
* POST `/presence` with `{"state":"listening","transcript":""}` for mic
  or playback transitions. Client states are idle/listening/speaking/error.
  Return to idle on stop. Presence is advisory and confers no authority.

## Wake and Voice ID

* Default off. Use local VAD, suppress playback and system/loopback sources.
  POST `/wake/enroll` (owner) three times with different short spoken phrases.
  DELETE `/wake/enroll` (owner) clears enrollment. Both return the wake object.
* POST `/wake/check` with a short clip starting with the configured wake phrase.
  On speaker and phrase match the response is
  `{"accepted":false,"challenge":"..."}`. Show the random phrase silently.
  POST a fresh clip repeating it to `/wake/verify` within 30 seconds.
  Only `{"accepted":true}` opens one command capture. Rejections return
  `{"accepted":false}`. No action authority. Keep push-to-talk via existing
  `/transcribe` available independently of wake.
* All three uploads use multipart `file` (16 kHz mono PCM16 WAV, 1–8 s),
  `source=microphone`, `playback_active=false`. No continuous stream.

## Pilot

* POST `/pilot/plans` with
  `{"dry_run":true,"steps":[{"app":"com.apple.TextEdit","action":"focus"},{"app":"com.apple.TextEdit","action":"press","target":"Save"}]}`.
  Actions are focus (no target), press (exact AX button title), screenshot
  (no target, one local window only). No text entry, scripts, keys or coordinates.
  Default dry_run true. Response contains `id`, `payload_hash`, `expires_at`,
  `steps`, `dry_run`, `status` (dry-run or approval-needed) and, only for live
  previews, `approval_token`. Display all exact steps. Dry runs end here.
* POST `/pilot/decide` (owner) with
  `{"id":"...","payload_hash":"...","approval_token":"...","approve":true,"screenshot_consent":false}`.
  Only a fresh `{"status":"authorized","id":"...","steps":[...],"expires_at":"..."}`
  permits local AX execution. Denial returns status rejected. Never retry a
  lost approval or execute a cached response. Compare with preview.
* Before **each** step POST `/pilot/next` (owner) with `{"id":"...","index":0}`
  (zero based). Execute only its returned `step` while locally armed.
  POST `/pilot/result` (owner) with `{"id":"...","outcome":"completed"}`
  or failed/stopped. POST `/pilot/stop` (no body) latches emergency stop,
  POST `/pilot/reset` (owner) re-arms without reviving old plans.
  Local stop must interrupt immediately even without connectivity. All
  timeouts/errors fail closed. Recheck local allowlist, frontmost PID, AX
  role and unique title. Require separate local consent for screenshots.
  Never upload images. Ubuntu only authorizes, never operates the Mac.

## Casual fast lane

POST `/casual` with `{"message":"Tell me a joke","provider":"openrouter","opt_in":true}`.
Provider is nvidia or openrouter. Default opt_in false. Display provider and
get explicit consent before sending. No history, files, tools, identity or
other fields accepted. Response `{"text":"...","routing":{"provider":"local","requested":"openrouter","reason":"disabled","latency_ms":12,"cloud_ms":0}}`.
Display actual and attempted providers. Treat output as untrusted display
text only. Use existing local chat for personal requests.

POST `/casual/preview` with the same fields to get `requested`, `provider`,
`reason`, and `public_prompt` (null when local). This only previews eligibility.
It never reads keys or calls a model. Show this exact public prompt before
consent. POST `/casual/stop` (owner) disables further cloud requests until
the operator removes the local kill file. The final routing object includes
`attempted` to distinguish a provider failure from local-only processing.

## Adapter handoff

Use these paths in place of provisional `/api/presence/*` mock paths.
Keep all credentials in a trusted native client or authenticated loopback
proxy. For browsers use a streaming fetch or a trusted same-origin SSE
proxy with CSRF protection. Native EventSource cannot set bearer headers.
Never put secrets in browser bundles, URLs, localStorage or logs. Subscribe
to the named `presence` event, replace partial text instead of appending it,
and distinguish authenticated status from dry-run fixtures. No network
failure or mock approval may cause AX execution. Settings are controlled
by the server operator. A HUD toggle cannot enable a disabled service.

Map `tool-running` and `approval-needed` to underscore variants if the client
uses those internally. Map `id` to previewId, `payload_hash` to payloadHash,
`app` to a bundle ID and `target` to an exact AXButton title. The server
accepts 1–8 steps and English button titles with letters and single spaces
only. Never translate a text payload into an AX press. Only use native
Accessibility on the paired Mac. A missing permission, ambiguous target,
changed app, secure field or unexpected dialog must abort the plan.

GET `/pilot/pending` (owner) returns `{"plans":[...]}` with live preview
objects. Fetch on connect and on approval-needed, including when a trusted
agent proposes steps with the registry's `mac_pilot_preview` tool. This tool
uses the same plan schema, defaults to dry-run and only submits previews to
the primary loopback bridge. It never returns approval tokens to the agent.
No free-form chat execution path is registered. Four pending plans and one
authorized plan maximum. Review within two minutes of creation. Stop,
reset and bridge restart invalidate plans. A reported outcome is a client
claim. The audit repository distinguishes release from client report.

The server accepts bounded POST bodies (Content-Length required, 270000
bytes maximum). Handle 401 for missing bridge authentication, 403 for
disabled features or policy refusal, 409 for stale or out-of-order state,
413 for size, 422 for invalid data, 429 for busy and 503 for unavailable
dependencies. If the local fallback also fails, `/casual` returns 503
with empty text and the routing disclosure. A 503 or lost response never implies that retrying an AX step
is safe. The SSE stream uses a 25-second idle comment, no polling or history.
Completed transcripts expire after 15 seconds, other stale states after
120 seconds. Show local recording and playback independently of network
state. Honor Reduce Motion, pause animations while idle, and avoid polling
or display-refresh timers in the idle HUD.

## Integration after both lanes report

1. Integrate both commits in a separate checkout, keeping the existing Mac
   widget intact. Run the backend tests and the client contract checks.
   Compare the actual paths, headers, SSE frames and approval round trip
   with the above before allowing any live behavior. Keep mock mode visibly
   distinct. This branch does not change a running process.
2. Apply non-secret values from [the example](../deploy/companion.env.example)
   to the primary trained-voice process only. Keep it on 127.0.0.1, one
   worker, no load balancing or failover for these routes. Use the existing
   internal owner ID, a private ASSISTANT_STATE_DIR outside the checkout,
   and the existing voice and inference settings. Inject independent strong
   CURIE_VOICE_API_TOKEN and CURIE_COMPANION_OWNER_TOKEN values via the
   existing vault runtime. Configure all other bridge callers to authenticate
   too. Do not store either token in shell history or dotenv files. Leave
   the owner token out of agent processes. Companion routes fail closed
   without a configured owner and voice token.
3. For agent proposals and emergency stop, share only the owner ID, state
   directory, Pilot flag, primary bridge port and vault-injected voice token
   with the local agent. Use the same private approval/audit repository.
   Validate with SQLite in an isolated state directory before activation.
   The stop tool and endpoint create `pilot.stopped` there. After an explicit
   reset, submit a fresh plan. An already released action cannot be recalled.
4. On the Mac, use the paired Keychain entries and a trusted local client.
   With existing SSH access over Tailscale, forward the bridge using
   `ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8010:127.0.0.1:8010 yi-server`.
   Check host identity. Do not bind a public listener. Test status, SSE
   and push-to-talk first. Grant Microphone only for capture, Accessibility
   only for live Pilot and Screen Recording only for a separately consented
   local window capture. Verify denial, unplugged network, emergency hotkey,
   app switch, repeated approval, harmless dry run and idle resource use
   on the actual Mac. Check local stop before any live test.
5. Wake needs the existing transcription Python with cached English
   faster-whisper base weights, plus optional `sherpa-onnx` in the bridge
   environment and an operator-provided compatible local English speaker
   embedding ONNX model at CURIE_SPEAKER_MODEL. See the
   [speaker extractor interface](https://github.com/k2-fsa/sherpa-onnx/blob/master/python-api-examples/speaker-identification.py).
   No on-demand model downloads. Enable wake explicitly, enroll three
   different phrases of at least three words and calibrate cosine similarity
   with the actual mic and model. The default 0.65 is provisional. Each
   sample must match every earlier one. Re-enroll after changing models.
   Only normalized vectors and phrase digests persist in the owner's
   hashed 0600 file in `voiceprints/` (0700). Short-lived transcription
   files are removed on return. Use private temporary storage. Test genuine
   speech, other speakers, TV, recordings and local playback. Source flags
   depend on a trusted capture client. The challenge reduces simple replay
   risk but cannot prove liveness or rule out synthetic voices. Voice ID
   never grants Pilot approval. No wake clip enters a cloud request.
6. To test the optional lane later, check provider terms and a free-only
   account first. Keep it disabled if cost cannot be guaranteed. Use
   Curie's encrypted credential store or Infisical through
   `services.credential_vault.put_credential` for that owner, provider
   `fast-lane-nvidia` or `fast-lane-openrouter`, with fields `api_key`
   (from secret input) and `free_only` (boolean true). This is an operator
   attestation, not a billing lookup. Never put provider keys in any
   plaintext file. No paid models, alternate endpoints or redirects.
   NVIDIA uses [Nemotron Nano Omni](https://build.nvidia.com/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning)
   under the [developer prototyping terms](https://docs.api.nvidia.com/nim/docs/product).
   OpenRouter uses [openrouter/free](https://openrouter.ai/docs/cookbook/get-started/free-models-router-playground).
   Require both remote-model and fast-lane flags on this bridge and explicit
   per-turn opt-in. Check other provider settings before enabling the shared
   remote flag. The only outbound prompts are the eight fixed mappings in
   [fast_lane.py](../llm/fast_lane.py). Reasons are no-consent, disabled,
   private-or-unknown, no-free-credential, public-casual, rate-limit and
   unavailable. Failures go directly to the local fast model. Latencies
   are per response. The kill file is `fast-lane.off` in ASSISTANT_STATE_DIR.
   It prevents new submissions and cannot recall an in-flight request.
   Preserve normal local chat, memory and proactive paths unchanged.
