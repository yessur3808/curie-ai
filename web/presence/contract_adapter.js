/**
 * Isolated Contract Adapter for Curie Presence, Wake/Voice ID, macOS Pilot,
 * and Cloud Fast Lane.
 *
 * When GPT's backend contract (`docs/ultron-adaptations-contract.md`) is live,
 * this adapter talks directly to the configured HTTP + SSE endpoints.
 * When live endpoints are absent (404 / unreachable / --mock), it transparently
 * switches to local dry-run/mock responses and sets `adapterMode = 'mock'` so
 * the UI never fakes live backend connectivity.
 */

import { inspectPilotSensitiveInput, previewPrivacyRoute } from './state.js';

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

export class PresenceContractAdapter {
  constructor(store, { baseUrl = '', fetchImpl = null, eventSourceFactory = null } = {}) {
    this.store = store;
    this.baseUrl = String(baseUrl || '').replace(/\/$/, '');
    this.fetchImpl = fetchImpl || (typeof fetch === 'function' ? fetch.bind(globalThis) : null);
    this.eventSourceFactory =
      eventSourceFactory || (typeof EventSource === 'function' ? (url) => new EventSource(url) : null);
    this._es = null;
    this._mode = 'mock';
  }

  get mode() {
    return this._mode;
  }

  _url(path) {
    return `${this.baseUrl}${path}`;
  }

  async bootstrap() {
    if (!this.fetchImpl) {
      this._setMock('Fetch unavailable; running in local mock adapter.');
      return { mode: 'mock', connected: false };
    }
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

  _setMock(reason) {
    this._mode = 'mock';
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
    try {
      const es = this.eventSourceFactory(this._url(CONTRACT_ENDPOINTS.events));
      this._es = es;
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

  handleEvent(envelope) {
    if (!envelope || typeof envelope !== 'object') return;
    const type = envelope.type || envelope.event;
    const data = envelope.data || envelope.payload || envelope;
    switch (type) {
      case 'snapshot':
        this.store.applyBackendSnapshot(data);
        break;
      case 'presence.state':
        if (data.state) {
          this.store.setPresenceState(data.state, {
            statusText: data.statusText || data.status_text,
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

  async _postJson(endpoint, body) {
    if (!this.fetchImpl || !this.store.getState().connected) {
      return null;
    }
    try {
      const resp = await this.fetchImpl(this._url(endpoint), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        body: JSON.stringify(body),
      });
      if (!resp.ok) return null;
      return await resp.json();
    } catch (_err) {
      return null;
    }
  }

  async transitionPresence(state, meta = {}) {
    this.store.setPresenceState(state, meta);
    await this._postJson(CONTRACT_ENDPOINTS.presenceState, { state, ...meta });
  }

  async updateWakeConfig(config) {
    this.store.setWakeConfig(config);
    await this._postJson(CONTRACT_ENDPOINTS.wakeConfig, config);
  }

  async captureEnrollmentSample(sample) {
    const res = this.store.recordEnrollmentSample(sample);
    await this._postJson(CONTRACT_ENDPOINTS.wakeEnroll, sample);
    return res;
  }

  async resetVoiceprint() {
    this.store.resetVoiceprint();
    await this._postJson(CONTRACT_ENDPOINTS.wakeReset, {});
  }

  async verifySpeakerSample(sample) {
    const res = this.store.recordSpeakerCheck(sample);
    await this._postJson(CONTRACT_ENDPOINTS.wakeVerify, sample);
    return res;
  }

  async updatePilotConfig(patch) {
    this.store.setPilotSettings(patch);
    await this._postJson(CONTRACT_ENDPOINTS.pilotConfig, patch);
  }

  async approvePilotPlan(planId, payloadHash) {
    const res = this.store.decidePilotPlan(planId, 'approve', { expectedHash: payloadHash });
    if (res.ok) {
      await this._postJson(CONTRACT_ENDPOINTS.pilotApprove, {
        plan_id: planId,
        payload_hash: payloadHash,
      });
    }
    return res;
  }

  async denyPilotPlan(planId) {
    const res = this.store.decidePilotPlan(planId, 'deny');
    await this._postJson(CONTRACT_ENDPOINTS.pilotDeny, { plan_id: planId });
    return res;
  }

  async triggerEmergencyStop(reason) {
    this.store.triggerEmergencyStop(reason);
    await this._postJson(CONTRACT_ENDPOINTS.pilotEmergencyStop, { active: true, reason });
  }

  async clearEmergencyStop() {
    this.store.clearEmergencyStop();
    await this._postJson(CONTRACT_ENDPOINTS.pilotEmergencyStop, { active: false });
  }

  async checkSensitiveInput(payload) {
    const localVerdict = inspectPilotSensitiveInput(payload);
    if (localVerdict.refused) {
      this.store.addPilotAudit('sensitive_input_refused', 'refused', localVerdict.message);
    }
    const remote = await this._postJson(CONTRACT_ENDPOINTS.pilotSensitiveCheck, payload);
    return remote || localVerdict;
  }

  async updateCloudConfig(patch) {
    this.store.setCloudSettings(patch);
    await this._postJson(CONTRACT_ENDPOINTS.cloudConfig, patch);
  }

  async toggleCloudKillSwitch(active) {
    this.store.setCloudSettings({ kill_switch: Boolean(active) });
    await this._postJson(CONTRACT_ENDPOINTS.cloudKillSwitch, { active: Boolean(active) });
  }

  async evaluateCloudRoute(promptText, contextFlags = {}) {
    const cloud = this.store.getState().cloud;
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
