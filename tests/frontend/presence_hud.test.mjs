import test from 'node:test';
import assert from 'node:assert/strict';

import {
  CLOUD_FAST_LANE_MODELS,
  PRESENCE_STATES,
  PresenceStore,
  createInitialState,
  inspectPilotSensitiveInput,
  isLikelyPaymentCard,
  previewPrivacyRoute,
} from '../../web/presence/state.js';
import {
  COMPANION_V1_ENDPOINTS,
  CONTRACT_ENDPOINTS,
  PresenceContractAdapter,
  mapCompanionStatusToSnapshot,
  normalizeCompanionState,
  toCompanionV1State,
} from '../../web/presence/contract_adapter.js';
import { renderOrbMarkup, shouldAnimateOrb } from '../../web/presence/orb_renderer.js';
import {
  TARGET_SAMPLE_RATE,
  bytesToBase64,
  captureLocalPcm16Snippet,
  float32ToPcm16Le,
} from '../../web/presence/audio_capture.js';

test('feature flags default OFF and safety defaults are strict', () => {
  const state = createInitialState();
  assert.equal(state.flags.wake_listening, false);
  assert.equal(state.flags.pilot_enabled, false);
  assert.equal(state.flags.cloud_fast_lane, false);
  assert.equal(state.wake.enabled, false);
  assert.equal(state.wake.wakePhrase, 'Curie');
  assert.equal(state.wake.cloudAudioPolicy, 'forbidden_local_only');
  assert.equal(state.pilot.enabled, false);
  assert.equal(state.pilot.dryRunMode, true);
  assert.equal(state.pilot.visionConsentEnabled, false);
  assert.equal(state.pilot.ubuntuDirectControl, false);
  assert.equal(state.cloud.enabled, false);
  assert.equal(state.cloud.kill_switch, false);
  assert.equal(state.cloud.vaultStatus.plaintextFilesForbidden, true);
});

test('all 7 presence states render cleanly and respect zero idle burn and reduced motion', () => {
  assert.deepEqual(PRESENCE_STATES, [
    'idle',
    'listening',
    'thinking',
    'speaking',
    'tool_running',
    'approval_needed',
    'error',
  ]);

  assert.equal(shouldAnimateOrb('idle', false), false);
  assert.equal(shouldAnimateOrb('error', false), false);
  assert.equal(shouldAnimateOrb('listening', false), true);
  assert.equal(shouldAnimateOrb('listening', true), false);

  for (const st of PRESENCE_STATES) {
    const svgNormal = renderOrbMarkup(st, { reducedMotion: false });
    assert.match(svgNormal, new RegExp(`data-state="${st}"`));
    if (st === 'idle' || st === 'error') {
      assert.match(svgNormal, /data-animated="false"/);
      assert.match(svgNormal, /orb-static/);
    } else {
      assert.match(svgNormal, /data-animated="true"/);
    }

    const svgReduced = renderOrbMarkup(st, { reducedMotion: true });
    assert.match(svgReduced, /data-animated="false"/);
    assert.match(svgReduced, /orb-static/);
  }
});

test('wake word enrollment, owner verification, non-owner and media rejection, and push-to-talk', () => {
  const store = new PresenceStore();

  // Rejects before enrollment
  const preEnroll = store.recordSpeakerCheck({ speakerType: 'owner', score: 0.95 });
  assert.equal(preEnroll.accepted, false);
  assert.equal(preEnroll.reason, 'voiceprint_not_enrolled');
  assert.equal(preEnroll.cloudAudioSent, false);

  // Enroll 3 short phrases
  assert.equal(store.recordEnrollmentSample({ phrase: 'Phrase 1' }).enrolled, false);
  assert.equal(store.recordEnrollmentSample({ phrase: 'Phrase 2' }).enrolled, false);
  assert.equal(store.recordEnrollmentSample({ phrase: 'Phrase 3' }).enrolled, true);
  assert.equal(store.getState().wake.voiceIdEnrolled, true);

  // Configurable wake phrase
  store.setWakeConfig({ enabled: true, wakePhrase: 'Hey Curie' });
  assert.equal(store.getState().wake.wakePhrase, 'Hey Curie');
  assert.equal(store.getState().flags.wake_listening, true);

  // Reject unknown voice and TV/media playback
  const stranger = store.recordSpeakerCheck({ speakerType: 'unknown_speaker', score: 0.35 });
  assert.equal(stranger.accepted, false);
  assert.equal(stranger.reason, 'non_owner_voice_rejected');

  const media = store.recordSpeakerCheck({ speakerType: 'media', score: 0.21 });
  assert.equal(media.accepted, false);
  assert.equal(media.reason, 'media_playback_rejected');

  // Accept owner voice -> visible listening state
  const owner = store.recordSpeakerCheck({ speakerType: 'owner', score: 0.92, phraseHeard: 'Hey Curie' });
  assert.equal(owner.accepted, true);
  assert.equal(owner.cloudAudioSent, false);
  assert.equal(store.getState().presence.state, 'listening');
  assert.equal(store.getState().wake.listeningVisible, true);

  // Push-to-Talk fallback toggles visible listening state
  store.setPushToTalk(false);
  assert.equal(store.getState().presence.state, 'idle');
  store.setPushToTalk(true);
  assert.equal(store.getState().presence.state, 'listening');
});

test('pilot refuses passwords, payment cards, CVVs, MFA codes, and AXSecureTextField', () => {
  assert.equal(isLikelyPaymentCard('4111 1111 1111 1111'), true);
  assert.equal(isLikelyPaymentCard('not a card 12345'), false);

  assert.equal(
    inspectPilotSensitiveInput({ text: 'hello', targetRole: 'AXSecureTextField' }).refused,
    true
  );
  assert.equal(
    inspectPilotSensitiveInput({ text: '4111-1111-1111-1111', targetRole: 'AXTextField' }).refused,
    true
  );
  assert.equal(
    inspectPilotSensitiveInput({ text: 'enter my password here', targetRole: 'AXTextField' }).refused,
    true
  );
  assert.equal(
    inspectPilotSensitiveInput({ text: 'CVV 999', targetRole: 'AXTextField' }).refused,
    true
  );
  assert.equal(
    inspectPilotSensitiveInput({ text: 'OTP code 441232', targetRole: 'AXTextField' }).refused,
    true
  );
  assert.equal(
    inspectPilotSensitiveInput({ text: 'Draft agenda for tomorrow', targetRole: 'AXTextArea' }).refused,
    false
  );
});

test('pilot approval gate enforces payload hash, allowlist, dry-run, and emergency stop', () => {
  const store = new PresenceStore();
  const plan = store.getState().pilot.pendingPlans[0];

  // Wrong hash rejected
  const badHash = store.decidePilotPlan(plan.plan_id, 'approve', { expectedHash: 'sha256:tampered' });
  assert.equal(badHash.ok, false);

  // Remove app from allowlist -> blocked
  store.setPilotSettings({ appAllowlist: ['Safari'] });
  const blockedApp = store.decidePilotPlan(plan.plan_id, 'approve', { expectedHash: plan.payload_hash });
  assert.equal(blockedApp.ok, false);

  // Restore allowlist -> approves in dry-run mode
  store.setPilotSettings({ appAllowlist: ['Notes', 'Safari'] });
  const approved = store.decidePilotPlan(plan.plan_id, 'approve', { expectedHash: plan.payload_hash });
  assert.equal(approved.ok, true);
  assert.equal(approved.status, 'completed_dry_run');

  // Emergency stop disables pilot and blocks re-enabling until cleared
  store.triggerEmergencyStop('Test E-Stop');
  assert.equal(store.getState().pilot.emergencyStopActive, true);
  assert.equal(store.getState().pilot.enabled, false);
  store.setPilotSettings({ enabled: true });
  assert.equal(store.getState().pilot.enabled, false);
  store.clearEmergencyStop();
  assert.equal(store.getState().pilot.emergencyStopActive, false);
  assert.equal(store.getState().pilot.enabled, false);
});

test('cloud fast lane only allows free NVIDIA Nemotron & OpenRouter, blocks private data, falls back on rate limit, respects kill switch', () => {
  assert.deepEqual(
    CLOUD_FAST_LANE_MODELS.map((m) => m.provider).sort(),
    ['nvidia_nim', 'openrouter']
  );
  assert.ok(CLOUD_FAST_LANE_MODELS.every((m) => m.costTier === 'free'));

  const store = new PresenceStore();
  // Off by default
  const offVerdict = previewPrivacyRoute('Tell me a fun space fact', {}, store.getState().cloud);
  assert.equal(offVerdict.route, 'local');

  // Opt in with NVIDIA Nemotron free
  store.setCloudSettings({ enabled: true, selected_providers: ['nvidia_nim'] });
  const casual = previewPrivacyRoute('Tell me a fun space fact', {}, store.getState().cloud);
  assert.equal(casual.route, 'cloud_fast_lane');
  assert.equal(casual.eligible, true);

  // Private domains never leave host
  for (const domain of ['memory', 'email', 'calendar', 'files', 'secrets', 'personal_data', 'tool_evidence']) {
    const blocked = previewPrivacyRoute('Quick question', { [domain]: true }, store.getState().cloud);
    assert.equal(blocked.route, 'local');
    assert.ok(blocked.blockedDomains.includes(domain));
  }

  // Prompt heuristics block email/calendar/secret content even without explicit flag
  const emailPrompt = previewPrivacyRoute('Draft a reply to my Gmail inbox message', {}, store.getState().cloud);
  assert.equal(emailPrompt.route, 'local');

  // Rate limit falls back to local
  store.setCloudSettings({ rate_limited: true });
  const rateLimited = previewPrivacyRoute('Tell me a fun space fact', {}, store.getState().cloud);
  assert.equal(rateLimited.route, 'local_fallback');
  assert.equal(store.getState().cloud.metrics.rateLimitFallbacks, 1);

  // Kill switch disables immediately
  store.setCloudSettings({ kill_switch: true });
  assert.equal(store.getState().cloud.enabled, false);
  assert.equal(store.getState().flags.cloud_fast_lane, false);
});

test('contract adapter falls back to mock cleanly when live endpoint fails and syncs when live responds', async () => {
  const storeOffline = new PresenceStore();
  const offlineAdapter = new PresenceContractAdapter(storeOffline, {
    baseUrl: 'http://127.0.0.1:19999',
    fetchImpl: async () => ({ ok: false, status: 404 }),
  });
  const offlineRes = await offlineAdapter.bootstrap();
  assert.equal(offlineRes.mode, 'mock');
  assert.equal(offlineRes.connected, false);

  const posted = [];
  const storeLive = new PresenceStore();
  const liveAdapter = new PresenceContractAdapter(storeLive, {
    baseUrl: 'http://127.0.0.1:8765',
    fetchImpl: async (url, init = {}) => {
      if (init.method === 'POST') {
        posted.push({ url, body: JSON.parse(init.body) });
        return { ok: true, status: 200, json: async () => ({ ok: true }) };
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({
          adapterMode: 'live',
          backendUrl: 'http://127.0.0.1:8000',
          presence: { state: 'thinking', statusText: 'From backend' },
        }),
      };
    },
    eventSourceFactory: () => ({ close() {} }),
  });

  const liveRes = await liveAdapter.bootstrap();
  assert.equal(liveRes.mode, 'live');
  assert.equal(liveRes.connected, true);
  assert.equal(storeLive.getState().presence.state, 'thinking');

  await liveAdapter.triggerEmergencyStop('Test live stop');
  assert.equal(posted.length, 1);
  assert.ok(posted[0].url.endsWith(CONTRACT_ENDPOINTS.pilotEmergencyStop));
  assert.equal(posted[0].body.active, true);
  liveAdapter.disconnectEvents();
});

test('reconciled Companion v1 adapter maps hyphen states, attaches X-Curie-CSRF without API tokens, and enforces monotonic SSE seq', async () => {
  assert.equal(normalizeCompanionState('tool-running'), 'tool_running');
  assert.equal(normalizeCompanionState('approval-needed'), 'approval_needed');
  assert.equal(toCompanionV1State('tool_running'), 'tool-running');
  assert.equal(toCompanionV1State('approval_needed'), 'approval-needed');

  const mapped = mapCompanionStatusToSnapshot({
    presence: { state: 'approval-needed', transcript: 'Approve click?', seq: 2 },
    wake: { enabled: false, phrase: 'Curie', enrolled: true, samples: 3 },
    pilot: { enabled: false, stopped: false, apps: ['Notes'] },
    cloud: { enabled: false, providers: ['nvidia'] },
  });
  assert.equal(mapped.presence.state, 'approval_needed');
  assert.equal(mapped.wake.voiceIdEnrolled, true);
  assert.deepEqual(mapped.cloud.selected_providers, ['nvidia_nim']);

  const calls = [];
  const sseListeners = {};
  const store = new PresenceStore();
  const adapter = new PresenceContractAdapter(store, {
    baseUrl: 'http://127.0.0.1:8765',
    fetchImpl: async (url, init = {}) => {
      calls.push({ url, method: init.method || 'GET', headers: init.headers || {}, body: init.body });
      if (url.endsWith(COMPANION_V1_ENDPOINTS.csrf)) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ csrf_token: 'csrf-nonce-42', companion_v1_configured: true }),
        };
      }
      if (url.endsWith(COMPANION_V1_ENDPOINTS.status)) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            presence: { state: 'tool-running', transcript: 'Running check', seq: 5 },
            wake: { enabled: false, phrase: 'Curie', enrolled: true, samples: 3 },
            pilot: { enabled: false, stopped: false, apps: ['Notes'] },
            cloud: { enabled: true, providers: ['nvidia'] },
          }),
        };
      }
      if (url.endsWith(COMPANION_V1_ENDPOINTS.pilotPending)) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            plans: [
              {
                id: 'plan-99',
                payload_hash: 'sha256:plan-99-hash',
                approval_token: 'tok-99',
                status: 'approval-needed',
                dry_run: true,
                steps: [{ app: 'Notes', action: 'focus', target: 'Notes' }],
              },
            ],
          }),
        };
      }
      if (url.endsWith(COMPANION_V1_ENDPOINTS.pilotDecide)) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ id: 'plan-99', status: 'authorized' }),
        };
      }
      if (url.endsWith(COMPANION_V1_ENDPOINTS.casualPreview)) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            provider: 'nvidia',
            model: 'nvidia/nemotron-free',
            public_prompt: 'Tell me a fun space fact',
          }),
        };
      }
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    },
    eventSourceFactory: (url) => ({
      url,
      addEventListener(name, fn) {
        sseListeners[name] = fn;
      },
      close() {},
    }),
  });

  const boot = await adapter.bootstrap();
  assert.equal(boot.mode, 'live');
  assert.equal(boot.protocol, 'companion_v1');
  assert.equal(adapter.isCompanionV1, true);
  assert.equal(store.getState().presence.state, 'tool_running');
  assert.equal(store.getState().pilot.pendingPlans[0].approval_token, 'tok-99');

  // Monotonic seq SSE: stale seq=3 is ignored, newer seq=7 updates state
  sseListeners.presence({ data: JSON.stringify({ state: 'idle', transcript: 'stale', seq: 3 }) });
  assert.equal(store.getState().presence.state, 'tool_running');
  sseListeners.presence({ data: JSON.stringify({ state: 'speaking', transcript: 'Done', seq: 7 }) });
  assert.equal(store.getState().presence.state, 'speaking');

  // Approve plan sends approval_token & X-Curie-CSRF, NEVER Authorization or X-Curie-Owner-Token
  const approved = await adapter.approvePilotPlan('plan-99', 'sha256:plan-99-hash', {
    approvalToken: 'tok-99',
    screenshotConsent: false,
    textConsent: true,
  });
  assert.equal(approved.ok, true);
  const decideCall = calls.find((c) => c.url.endsWith(COMPANION_V1_ENDPOINTS.pilotDecide));
  assert.equal(decideCall.headers['X-Curie-CSRF'], 'csrf-nonce-42');
  assert.equal(decideCall.headers.Authorization, undefined);
  assert.equal(decideCall.headers['X-Curie-Owner-Token'], undefined);
  const decideBody = JSON.parse(decideCall.body);
  assert.equal(decideBody.approval_token, 'tok-99');
  assert.equal(decideBody.text_consent, true);

  // Casual preview returns public_prompt
  const preview = await adapter.evaluateCloudRoute('Tell me a fun space fact', {});
  assert.equal(preview.route, 'cloud_fast_lane');
  assert.equal(preview.publicPrompt, 'Tell me a fun space fact');
  adapter.disconnectEvents();
});

test('local audio capture helper resamples to 16 kHz PCM16 LE and falls back cleanly when headless', async () => {
  const input48k = new Float32Array(4800);
  for (let i = 0; i < input48k.length; i += 1) {
    input48k[i] = Math.sin((2 * Math.PI * 220 * i) / 48000) * 0.5;
  }
  const pcmBytes = float32ToPcm16Le(input48k, 48000);
  assert.equal(TARGET_SAMPLE_RATE, 16000);
  assert.equal(pcmBytes.length, 1600 * 2);
  const b64 = bytesToBase64(pcmBytes);
  assert.ok(b64.length > 100);

  // Headless Node environment has no navigator.mediaDevices -> returns captured: false gracefully
  const fallback = await captureLocalPcm16Snippet({ durationMs: 300 });
  assert.equal(fallback.captured, false);
});
