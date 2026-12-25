/**
 * Reconciled Contract Adapter for Curie Companion v1 (`/companion/v1/*`)
 * via the trusted Rust loopback BFF proxy (`curie-presence` / `curie-gateway`),
 * with transparent fallback to isolated Mock/Dry-Run mode.
 *
 * Security invariants (matching `docs/ultron-adaptations-contract.md`):
 *   - Browser JS NEVER stores or sends `CURIE_VOICE_API_TOKEN` or
 *     `CURIE_COMPANION_OWNER_TOKEN`. The Rust loopback BFF injects them server-side.
 *   - Browser mutations send the per-session `X-Curie-CSRF` header fetched from
 *     `/api/presence/csrf`.
 *   - Hyphenated Companion v1 states (`tool-running`, `approval-needed`) map
 *     cleanly to internal underscore states (`tool_running`, `approval_needed`).
 *   - Subscribes to named `event: presence` SSE events and enforces monotonic `seq`
 *     replacement (replacing partial transcript text instead of duplicating).
 */

import { inspectPilotSensitiveInput, previewPrivacyRoute } from './state.js';

export const COMPANION_V1_ENDPOINTS = Object.freeze({
  csrf: '/api/presence/csrf',
  status: '/companion/v1/status',
  events: '/companion/v1/events',
  presence: '/companion/v1/presence',
  wakeEnroll: '/companion/v1/wake/enroll',
  pilotPending: '/companion/v1/pilot/pending',
  pilotPlans: '/companion/v1/pilot/plans',
  pilotDecide: '/companion/v1/pilot/decide',
  pilotStop: '/companion/v1/pilot/stop',
  pilotReset: '/companion/v1/pilot/reset',
  casualPreview: '/companion/v1/casual/preview',
  casual: '/companion/v1/casual',
  casualStop: '/companion/v1/casual/stop',
});

export const CONTRACT_ENDPOINTS = Object.freeze({
  state: '/api/presence/state',
  events: '/api/presence/events',
  presenceState: '/api/presence/state/transition',
  wakeConfig: '/api/presence/wake/config',
  wakeEnroll: '/api/presence/wake/enroll',
  wakeVerify: '/api/presence/wake/verify',
  wakeReset: '/api/presence/wake/reset',
  pilotConfig: '/api/presence/pilot/config',
  pilotApprove: '/api/presence/pilot/approve',
  pilotDeny: '/api/presence/pilot/deny',
  pilotEmergencyStop: '/api/presence/pilot/emergency-stop',
  pilotSensitiveCheck: '/api/presence/pilot/check-input',
  cloudConfig: '/api/presence/cloud/config',
  cloudKillSwitch: '/api/presence/cloud/kill-switch',
  cloudRoutePreview: '/api/presence/cloud/route-preview',
});

export const CONTRACT_EVENTS = Object.freeze([
  'presence',
  'presence.state',
  'transcript.delta',
  'transcript.final',
  'wake.detected',
  'wake.rejected',
  'pilot.plan_proposed',
  'pilot.plan_updated',
  'pilot.emergency_stop',
  'cloud.disclosure',
  'cloud.rate_limit_fallback',
]);

export function normalizeCompanionState(rawState) {
  const s = String(rawState || 'idle').trim();
  if (s === 'tool-running') return 'tool_running';
  if (s === 'approval-needed') return 'approval_needed';
  return s || 'idle';
}

export function toCompanionV1State(internalState) {
  const s = String(internalState || 'idle').trim();
  if (s === 'tool_running') return 'tool-running';
  if (s === 'approval_needed') return 'approval-needed';
  return s || 'idle';
}

export function mapCompanionStatusToSnapshot(statusObj) {
  if (!statusObj || typeof statusObj !== 'object') return {};
  const p = statusObj.presence || {};
  const w = statusObj.wake || {};
  const pi = statusObj.pilot || {};
  const c = statusObj.cloud || {};
  return {
    adapterMode: 'live',
    flags: {
      wake_listening: Boolean(w.enabled),
      pilot_enabled: Boolean(pi.enabled),
      cloud_fast_lane: Boolean(c.enabled),
    },
    presence: {
      state: normalizeCompanionState(p.state),
      statusText: p.transcript || `Companion v1 state: ${p.state || 'idle'}`,
    },
    wake: {
      enabled: Boolean(w.enabled),
      wakePhrase: w.phrase || 'Curie',
      voiceIdEnrolled: Boolean(w.enrolled),
      enrollmentStep: Number(w.samples || 0),
    },
    pilot: {
      enabled: Boolean(pi.enabled),
      emergencyStopActive: Boolean(pi.stopped),
      appAllowlist: Array.isArray(pi.apps) ? pi.apps : [],
      companionConnected: true,
    },
    cloud: {
      enabled: Boolean(c.enabled),
      selected_providers: Array.isArray(c.providers)
        ? c.providers.map((pName) => (pName === 'nvidia' ? 'nvidia_nim' : pName))
        : [],
    },
  };
}

export class PresenceContractAdapter {
  constructor(store, { baseUrl = '', fetchImpl = null, eventSourceFactory = null } = {}) {
    this.store = store;
    this.baseUrl = String(baseUrl || '').replace(/\/$/, '');
    this.fetchImpl = fetchImpl || (typeof fetch === 'function' ? fetch.bind(globalThis) : null);
    this.eventSourceFactory =
      eventSourceFactory || (typeof EventSource === 'function' ? (url) => new EventSource(url) : null);
    this._es = null;
    this._mode = 'mock'; // 'live' (Companion v1 BFF) | 'mock'
    this._companionV1 = false;
    this._csrfToken = null;
    this._lastPresenceSeq = -1;
  }

  get mode() {
    return this._mode;
  }

  get isCompanionV1() {
    return this._companionV1;
  }

  _url(path) {
    return `${this.baseUrl}${path}`;
  }

  async _fetchCsrf() {
    if (!this.fetchImpl) return null;
    try {
      const resp = await this.fetchImpl(this._url(COMPANION_V1_ENDPOINTS.csrf), {
        headers: { Accept: 'application/json' },
      });
      if (!resp.ok) return null;
      const data = await resp.json();
      this._csrfToken = data.csrf_token || null;
      return data;
    } catch (_err) {
      return null;
    }
  }

  async bootstrap() {
    if (!this.fetchImpl) {
      this._setMock('Fetch unavailable; running in local mock adapter.');
      return { mode: 'mock', connected: false };
    }

    // 1) Prefer reconciled Companion v1 BFF when configured on the loopback proxy
    const csrfMeta = await this._fetchCsrf();
    if (csrfMeta?.companion_v1_configured) {
      try {
        const resp = await this.fetchImpl(this._url(COMPANION_V1_ENDPOINTS.status), {
          headers: { Accept: 'application/json' },
        });
        if (resp.ok) {
          const statusObj = await resp.json();
          this._mode = 'live';
          this._companionV1 = true;
          this._lastPresenceSeq = Number(statusObj?.presence?.seq ?? 0);
          this.store.applyBackendSnapshot(mapCompanionStatusToSnapshot(statusObj));
          this.store.setAdapterMeta({
            adapterMode: 'live',
            backendUrl: `${this.baseUrl}/companion/v1 (BFF)`,
            connected: true,
          });
          await this.refreshCompanionPendingPlans();
          this.connectEvents();
          return { mode: 'live', protocol: 'companion_v1', connected: true };
        }
      } catch (_err) {
        // Fall through cleanly to local presence state / mock mode.
      }
    }

    // 2) Fall back to local Rust presence server / mock adapter
    try {
      const resp = await this.fetchImpl(this._url(CONTRACT_ENDPOINTS.state), {
        headers: { Accept: 'application/json' },
      });
      if (!resp.ok) {
        this._setMock(`Backend returned HTTP ${resp.status}; using isolated mock adapter.`);
        return { mode: 'mock', connected: false };
      }
      const data = await resp.json();
      const mode = data.adapterMode === 'live' ? 'live' : 'mock';
      this._mode = mode;
      this._companionV1 = false;
      this.store.applyBackendSnapshot(data);
      this.store.setAdapterMeta({
        adapterMode: mode,
        backendUrl: data.backendUrl || this.baseUrl || 'local-presence-server',
        connected: true,
      });
      this.connectEvents();
      return { mode, connected: true };
    } catch (_err) {
      this._setMock('Local/live presence endpoint unreachable; using in-browser mock adapter.');
      return { mode: 'mock', connected: false };
    }
  }

  async refreshCompanionPendingPlans() {
    if (!this._companionV1 || !this.fetchImpl) return;
    try {
      const resp = await this.fetchImpl(this._url(COMPANION_V1_ENDPOINTS.pilotPending), {
        headers: { Accept: 'application/json' },
      });
      if (!resp.ok) return;
      const data = await resp.json();
      const plans = (data.plans || []).map((p) => ({
        plan_id: p.id,
        preview_id: p.id,
        payload_hash: p.payload_hash,
        approval_token: p.approval_token || null,
        title: `Pilot plan (${(p.steps || []).length} step(s))`,
        app: p.steps?.[0]?.app || 'macOS',
        risk: 'mutating',
        requires_approval: true,
        uses_vision: (p.steps || []).some((s) => s.action === 'screenshot'),
        dry_run: Boolean(p.dry_run),
        status: normalizeCompanionState(p.status || 'approval-needed'),
        steps: (p.steps || []).map((s, idx) => ({
          index: idx + 1,
          action: s.action,
          target: s.target || s.app,
          mutating: s.action !== 'focus',
          detail: s.text ? `Type text (${s.text.length} chars)` : `${s.action} on ${s.app}`,
        })),
      }));
      this.store.applyBackendSnapshot({ pilot: { pendingPlans: plans } });
    } catch (_err) {
      // Fail closed; never invent approvals.
    }
  }

  _setMock(reason) {
    this._mode = 'mock';
    this._companionV1 = false;
    this.store.setAdapterMeta({
      adapterMode: 'mock',
      backendUrl: null,
      connected: false,
    });
    this.store.appendTranscript({
      speaker: 'system',
      text: reason,
      route: 'local',
      model: 'mock-adapter',
    });
  }

  connectEvents() {
    if (!this.eventSourceFactory) return;
    this.disconnectEvents();
    const ssePath = this._companionV1 ? COMPANION_V1_ENDPOINTS.events : CONTRACT_ENDPOINTS.events;
    try {
      const es = this.eventSourceFactory(this._url(ssePath));
      this._es = es;
      if (typeof es.addEventListener === 'function') {
        es.addEventListener('presence', (evt) => {
          try {
            const payload = JSON.parse(evt.data);
            this.handleCompanionPresenceEvent(payload);
          } catch (_err) {
            // Ignore malformed keepalive frames.
          }
        });
      }
      es.onmessage = (evt) => {
        try {
          const payload = JSON.parse(evt.data);
          this.handleEvent(payload);
        } catch (_err) {
          // Ignore malformed keepalive frames.
        }
      };
      es.onerror = () => {
        this.store.setAdapterMeta({ connected: false });
      };
      es.onopen = () => {
        this.store.setAdapterMeta({ connected: true });
      };
    } catch (_err) {
      // EventSource not supported in this test context.
    }
  }

  disconnectEvents() {
    if (this._es && typeof this._es.close === 'function') {
      this._es.close();
    }
    this._es = null;
  }

  /**
   * Handles Companion v1 named `event: presence` frames with monotonic `seq`
   * ordering, replacing live partial transcript instead of appending duplicates.
   */
  handleCompanionPresenceEvent(payload) {
    if (!payload || typeof payload !== 'object') return;
    const seq = Number(payload.seq ?? 0);
    if (Number.isFinite(seq) && seq < this._lastPresenceSeq) {
      return;
    }
    this._lastPresenceSeq = seq;
    const mappedState = normalizeCompanionState(payload.state);
    this.store.setPresenceState(mappedState, {
      statusText: payload.transcript || undefined,
    });
    if (mappedState === 'approval_needed') {
      this.refreshCompanionPendingPlans();
    }
  }

  handleEvent(envelope) {
    if (!envelope || typeof envelope !== 'object') return;
    if ('seq' in envelope && 'state' in envelope && !envelope.type) {
      this.handleCompanionPresenceEvent(envelope);
      return;
    }
    const type = envelope.type || envelope.event;
    const data = envelope.data || envelope.payload || envelope;
    switch (type) {
      case 'snapshot':
        this.store.applyBackendSnapshot(data);
        break;
      case 'presence':
      case 'presence.state':
        if (data.state) {
          this.store.setPresenceState(normalizeCompanionState(data.state), {
            statusText: data.transcript || data.statusText || data.status_text,
            activeTool: data.activeTool || data.active_tool,
            errorDetail: data.errorDetail || data.error_detail,
          });
        }
        break;
      case 'transcript.final':
      case 'transcript.delta':
        this.store.appendTranscript(data);
        break;
      case 'wake.detected':
      case 'wake.rejected':
        this.store.recordSpeakerCheck({
          speakerType: data.speaker_type || data.speakerType || (type === 'wake.detected' ? 'owner' : 'unknown'),
          score: data.score ?? (type === 'wake.detected' ? 0.91 : 0.31),
          phraseHeard: data.phrase || data.phraseHeard,
        });
        break;
      case 'pilot.emergency_stop':
        this.store.triggerEmergencyStop(data.reason || 'Remote emergency stop received');
        break;
      case 'cloud.rate_limit_fallback':
        this.store.setCloudSettings({ rate_limited: true });
        break;
      default:
        break;
    }
  }

  async _postJson(endpoint, body, { method = 'POST' } = {}) {
    if (!this.fetchImpl || !this.store.getState().connected) {
      return null;
    }
    const headers = { 'Content-Type': 'application/json', Accept: 'application/json' };
    if (this._csrfToken) {
      headers['X-Curie-CSRF'] = this._csrfToken;
    }
    try {
      const resp = await this.fetchImpl(this._url(endpoint), {
        method,
        headers,
        body: method === 'DELETE' ? undefined : JSON.stringify(body),
      });
      if (!resp.ok) return null;
      return await resp.json();
    } catch (_err) {
      return null;
    }
  }

  async transitionPresence(state, meta = {}) {
    const normalized = normalizeCompanionState(state);
    this.store.setPresenceState(normalized, meta);
    if (this._companionV1) {
      await this._postJson(COMPANION_V1_ENDPOINTS.presence, {
        state: toCompanionV1State(normalized),
        transcript: meta.statusText || '',
      });
      return;
    }
    await this._postJson(CONTRACT_ENDPOINTS.presenceState, { state: normalized, ...meta });
  }

  async updateWakeConfig(config) {
    this.store.setWakeConfig(config);
    if (!this._companionV1) {
      await this._postJson(CONTRACT_ENDPOINTS.wakeConfig, config);
    }
  }

  async captureEnrollmentSample(sample) {
    const res = this.store.recordEnrollmentSample(sample);
    if (!this._companionV1) {
      await this._postJson(CONTRACT_ENDPOINTS.wakeEnroll, sample);
    }
    return res;
  }

  async resetVoiceprint() {
    this.store.resetVoiceprint();
    if (this._companionV1) {
      await this._postJson(COMPANION_V1_ENDPOINTS.wakeEnroll, {}, { method: 'DELETE' });
      return;
    }
    await this._postJson(CONTRACT_ENDPOINTS.wakeReset, {});
  }

  async verifySpeakerSample(sample) {
    const res = this.store.recordSpeakerCheck(sample);
    if (!this._companionV1) {
      await this._postJson(CONTRACT_ENDPOINTS.wakeVerify, sample);
    }
    return res;
  }

  async updatePilotConfig(patch) {
    this.store.setPilotSettings(patch);
    if (!this._companionV1) {
      await this._postJson(CONTRACT_ENDPOINTS.pilotConfig, patch);
    }
  }

  async approvePilotPlan(planId, payloadHash, { approvalToken = null, screenshotConsent = false, textConsent = false } = {}) {
    if (this._companionV1) {
      const live = await this._postJson(COMPANION_V1_ENDPOINTS.pilotDecide, {
        id: planId,
        payload_hash: payloadHash,
        approval_token: approvalToken,
        approve: true,
        screenshot_consent: Boolean(screenshotConsent),
        text_consent: Boolean(textConsent),
      });
      if (!live || live.status !== 'authorized') {
        return { ok: false, error: 'Live Companion v1 authorization failed or refused' };
      }
      this.store.addPilotAudit('plan_approved', 'authorized', `Companion v1 authorized ${planId}`);
      return { ok: true, status: 'authorized', authorization: live };
    }

    const res = this.store.decidePilotPlan(planId, 'approve', { expectedHash: payloadHash });
    if (res.ok) {
      await this._postJson(CONTRACT_ENDPOINTS.pilotApprove, {
        plan_id: planId,
        payload_hash: payloadHash,
      });
    }
    return res;
  }

  async denyPilotPlan(planId, { payloadHash = '', approvalToken = null } = {}) {
    if (this._companionV1) {
      await this._postJson(COMPANION_V1_ENDPOINTS.pilotDecide, {
        id: planId,
        payload_hash: payloadHash,
        approval_token: approvalToken,
        approve: false,
        screenshot_consent: false,
        text_consent: false,
      });
    }
    const res = this.store.decidePilotPlan(planId, 'deny');
    if (!this._companionV1) {
      await this._postJson(CONTRACT_ENDPOINTS.pilotDeny, { plan_id: planId });
    }
    return res;
  }

  async triggerEmergencyStop(reason) {
    this.store.triggerEmergencyStop(reason);
    if (this._companionV1) {
      await this._postJson(COMPANION_V1_ENDPOINTS.pilotStop, {});
      return;
    }
    await this._postJson(CONTRACT_ENDPOINTS.pilotEmergencyStop, { active: true, reason });
  }

  async clearEmergencyStop() {
    this.store.clearEmergencyStop();
    if (this._companionV1) {
      await this._postJson(COMPANION_V1_ENDPOINTS.pilotReset, {});
      return;
    }
    await this._postJson(CONTRACT_ENDPOINTS.pilotEmergencyStop, { active: false });
  }

  async checkSensitiveInput(payload) {
    const localVerdict = inspectPilotSensitiveInput(payload);
    if (localVerdict.refused) {
      this.store.addPilotAudit('sensitive_input_refused', 'refused', localVerdict.message);
    }
    if (this._companionV1) {
      return localVerdict;
    }
    const remote = await this._postJson(CONTRACT_ENDPOINTS.pilotSensitiveCheck, payload);
    return remote || localVerdict;
  }

  async updateCloudConfig(patch) {
    this.store.setCloudSettings(patch);
    if (!this._companionV1) {
      await this._postJson(CONTRACT_ENDPOINTS.cloudConfig, patch);
    }
  }

  async toggleCloudKillSwitch(active) {
    this.store.setCloudSettings({ kill_switch: Boolean(active) });
    if (this._companionV1 && active) {
      await this._postJson(COMPANION_V1_ENDPOINTS.casualStop, {});
      return;
    }
    await this._postJson(CONTRACT_ENDPOINTS.cloudKillSwitch, { active: Boolean(active) });
  }

  async evaluateCloudRoute(promptText, contextFlags = {}) {
    const cloud = this.store.getState().cloud;
    if (this._companionV1) {
      const provider = cloud.selected_providers.includes('nvidia_nim') ? 'nvidia' : 'openrouter';
      const preview = await this._postJson(COMPANION_V1_ENDPOINTS.casualPreview, {
        message: promptText,
        provider,
        opt_in: Boolean(cloud.enabled && !cloud.kill_switch),
      });
      if (preview) {
        const isCloud = preview.provider && preview.provider !== 'local';
        const verdict = {
          route: isCloud ? 'cloud_fast_lane' : 'local',
          eligible: Boolean(isCloud),
          provider: preview.provider || 'local',
          model: preview.model || 'local',
          publicPrompt: preview.public_prompt || null,
          blockedDomains: isCloud ? [] : [preview.reason || 'policy_block'],
          reason: preview.public_prompt
            ? `Eligible for ${preview.provider} (${preview.model}) with public_prompt: "${preview.public_prompt}"`
            : `Kept local (${preview.reason || 'disabled'}).`,
        };
        this.store.recordCloudRouteResult(verdict, isCloud ? 160 : 410);
        return verdict;
      }
    }

    const verdict = previewPrivacyRoute(promptText, contextFlags, cloud);
    const simulatedLatency = verdict.route === 'cloud_fast_lane' ? 165 : 410;
    this.store.recordCloudRouteResult(verdict, simulatedLatency);
    this.store.appendTranscript({
      speaker: 'user',
      text: promptText,
      route: verdict.route,
      model: verdict.model || 'local GGUF',
    });
    this.store.appendTranscript({
      speaker: 'curie',
      text: verdict.reason,
      route: verdict.route,
      model: verdict.model || 'local GGUF',
      provider: verdict.provider || 'Curie Local Runtime',
    });
    await this._postJson(CONTRACT_ENDPOINTS.cloudRoutePreview, {
      prompt: promptText,
      context_flags: contextFlags,
    });
    return verdict;
  }
}
