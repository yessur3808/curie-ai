/**
 * Canonical client-side state store and safety/domain helpers for Curie's
 * Presence HUD, Wake Word + Voice ID, macOS Pilot, and Cloud Fast Lane.
 *
 * All three opt-in capabilities default to OFF:
 *   - flags.wake_listening = false
 *   - flags.pilot_enabled = false
 *   - flags.cloud_fast_lane = false
 */

export const PRESENCE_STATES = Object.freeze([
  'idle',
  'listening',
  'thinking',
  'speaking',
  'tool_running',
  'approval_needed',
  'error',
]);

export const PRESENCE_STATE_META = Object.freeze({
  idle: {
    label: 'Idle',
    shortLabel: 'IDLE',
    description: 'Standing by at zero idle GPU/CPU animation cost.',
    accent: '#38bdf8',
    badgeIcon: '○',
    animates: false,
  },
  listening: {
    label: 'Listening',
    shortLabel: 'MIC ON',
    description: 'Local microphone capture active (never streamed to cloud).',
    accent: '#22c55e',
    badgeIcon: '◉',
    animates: true,
  },
  thinking: {
    label: 'Thinking',
    shortLabel: 'THINK',
    description: 'Reasoning locally or checking tool plans.',
    accent: '#a78bfa',
    badgeIcon: '◌',
    animates: true,
  },
  speaking: {
    label: 'Speaking',
    shortLabel: 'VOICE',
    description: 'Synthesizing with Curie trained voice.',
    accent: '#06b6d4',
    badgeIcon: '◈',
    animates: true,
  },
  tool_running: {
    label: 'Tool Running',
    shortLabel: 'TOOL',
    description: 'Executing an approved tool or dry-run preview.',
    accent: '#f59e0b',
    badgeIcon: '⚙',
    animates: true,
  },
  approval_needed: {
    label: 'Approval Needed',
    shortLabel: 'APPROVE',
    description: 'Paused at Curie approval gate awaiting owner confirmation.',
    accent: '#f97316',
    badgeIcon: '!',
    animates: true,
  },
  error: {
    label: 'Error',
    shortLabel: 'ERROR',
    description: 'Action or transport error — review status details.',
    accent: '#ef4444',
    badgeIcon: '✕',
    animates: false,
  },
});

export const ENROLLMENT_PHRASES = Object.freeze([
  'Curie, check my schedule for tomorrow morning.',
  'Curie, pause and wait for my approval.',
  'Curie, switch to local private mode.',
]);

export const MUTATING_PILOT_ACTIONS = Object.freeze([
  'send',
  'delete',
  'buy',
  'install',
  'submit',
  'type_text',
  'click_submit',
  'shell',
  'file_write',
]);

export const CLOUD_FAST_LANE_MODELS = Object.freeze([
  {
    id: 'nvidia/nemotron-free',
    provider: 'nvidia_nim',
    providerLabel: 'NVIDIA Nemotron (Free)',
    model: 'nvidia/llama-3.3-nemotron-super-49b-v1:free',
    vaultKeyName: 'NVIDIA_API_KEY',
    costTier: 'free',
  },
  {
    id: 'openrouter/free-router',
    provider: 'openrouter',
    providerLabel: 'OpenRouter Free Models',
    model: 'openrouter/free',
    vaultKeyName: 'OPENROUTER_API_KEY',
    costTier: 'free',
  },
]);

export const PRIVACY_PROTECTED_DOMAINS = Object.freeze([
  { id: 'memory', label: 'Personal memory & profile facts' },
  { id: 'email', label: 'Email & Gmail contents' },
  { id: 'calendar', label: 'Calendar events & schedules' },
  { id: 'files', label: 'Local files & workspace code' },
  { id: 'secrets', label: 'Secrets, tokens & vault entries' },
  { id: 'personal_data', label: 'Personal identifiers & health/finance data' },
  { id: 'tool_evidence', label: 'Tool outputs & Pilot screenshots' },
]);

const SENSITIVE_FIELD_PATTERNS = [
  { reason: 'password_field', pattern: /\b(password|passwd|passphrase|pin\s*code|secret\s*key|login\s*code)\b/i },
  { reason: 'payment_card', pattern: /\b(?:\d[ -]*?){13,19}\b/ },
  { reason: 'cvv_or_security_code', pattern: /\b(cvv|cvc|security\s*code|card\s*verification)\b/i },
  { reason: 'otp_or_mfa', pattern: /\b(2fa|mfa|otp|one[- ]time\s*(?:code|password)|authenticator\s*code)\b/i },
  { reason: 'private_key_or_token', pattern: /(-----BEGIN [A-Z ]*PRIVATE KEY-----|sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|nvapi-[A-Za-z0-9_-]{16,})/i },
];

const PRIVATE_ROUTE_PATTERNS = [
  { domain: 'memory', pattern: /\b(remember|my\s+memory|what\s+do\s+you\s+know\s+about\s+me|my\s+preferences)\b/i },
  { domain: 'email', pattern: /\b(email|gmail|inbox|draft\s+to|reply\s+to\s+mail)\b/i },
  { domain: 'calendar', pattern: /\b(calendar|meeting|schedule|appointment|agenda)\b/i },
  { domain: 'files', pattern: /\b(file|folder|desktop|documents|repo|codebase|read\s+my\s+notes)\b/i },
  { domain: 'secrets', pattern: /\b(password|token|api\s*key|secret|vault|credential|ssh\s*key)\b/i },
  { domain: 'personal_data', pattern: /\b(ssn|passport|bank|schwab|portfolio|address|phone\s*number|credit\s*card|medical)\b/i },
  { domain: 'tool_evidence', pattern: /\b(tool\s+output|screenshot|pilot|accessibility\s+tree|terminal\s+log)\b/i },
];

/**
 * Luhn check used to catch payment card numbers even with spaces or dashes.
 */
export function isLikelyPaymentCard(text) {
  const matches = String(text || '').match(/(?:\d[ -]*?){13,19}/g);
  if (!matches) return false;
  for (const raw of matches) {
    const digits = raw.replace(/\D/g, '');
    if (digits.length < 13 || digits.length > 19) continue;
    let sum = 0;
    let shouldDouble = false;
    for (let i = digits.length - 1; i >= 0; i -= 1) {
      let digit = Number(digits[i]);
      if (shouldDouble) {
        digit *= 2;
        if (digit > 9) digit -= 9;
      }
      sum += digit;
      shouldDouble = !shouldDouble;
    }
    if (sum % 10 === 0) return true;
  }
  return false;
}

/**
 * Client-side mirror of Pilot's sensitive input refusal guard.
 * Refuses passwords, payment cards, CVVs, MFA codes, secure text fields, and secrets.
 */
export function inspectPilotSensitiveInput({ text = '', targetRole = '', targetLabel = '' } = {}) {
  const roleLower = String(targetRole || '').toLowerCase();
  if (roleLower.includes('secure') || roleLower === 'axsecuretextfield') {
    return {
      refused: true,
      reason: 'secure_text_field',
      message: 'Refused: Pilot will never type into macOS secure/password fields (AXSecureTextField).',
    };
  }
  if (isLikelyPaymentCard(text)) {
    return {
      refused: true,
      reason: 'payment_card_luhn',
      message: 'Refused: Pilot will never type payment card numbers.',
    };
  }
  const combined = `${targetLabel} ${text}`;
  for (const rule of SENSITIVE_FIELD_PATTERNS) {
    if (rule.pattern.test(combined)) {
      return {
        refused: true,
        reason: rule.reason,
        message: `Refused: sensitive input blocked (${rule.reason.replace(/_/g, ' ')}).`,
      };
    }
  }
  return { refused: false, reason: null, message: 'Input passed sensitive-field screen.' };
}

/**
 * Client-side preview of the Privacy Router classification for Cloud Fast Lane.
 * Server-side enforcement remains authoritative; UI uses this to explain routing clearly.
 */
export function previewPrivacyRoute(promptText, contextFlags = {}, cloudConfig = {}) {
  if (cloudConfig.kill_switch) {
    return {
      route: 'local',
      eligible: false,
      blockedDomains: ['kill_switch'],
      reason: 'Cloud Fast Lane kill switch is active — routed to local model.',
    };
  }
  if (!cloudConfig.enabled) {
    return {
      route: 'local',
      eligible: false,
      blockedDomains: ['feature_disabled'],
      reason: 'Cloud Fast Lane is disabled by default — routed to local model.',
    };
  }

  const blocked = [];
  for (const domain of PRIVACY_PROTECTED_DOMAINS) {
    if (contextFlags[domain.id]) {
      blocked.push(domain.id);
    }
  }
  const text = String(promptText || '');
  for (const rule of PRIVATE_ROUTE_PATTERNS) {
    if (rule.pattern.test(text) && !blocked.includes(rule.domain)) {
      blocked.push(rule.domain);
    }
  }

  if (blocked.length > 0) {
    return {
      route: 'local',
      eligible: false,
      blockedDomains: blocked,
      reason: `Privacy router kept turn local (${blocked.join(', ')} never leave this host).`,
    };
  }

  const selectedModel = (cloudConfig.allowed_models || []).find((m) =>
    cloudConfig.selected_providers?.includes(m.provider)
  );
  if (!selectedModel) {
    return {
      route: 'local',
      eligible: false,
      blockedDomains: ['no_provider_opted_in'],
      reason: 'No free cloud provider opted in — routed to local model.',
    };
  }
  if (cloudConfig.rate_limited) {
    return {
      route: 'local_fallback',
      eligible: false,
      blockedDomains: ['rate_limited'],
      reason: 'Free cloud provider rate-limited — fell back to local model automatically.',
    };
  }
  return {
    route: 'cloud_fast_lane',
    eligible: true,
    provider: selectedModel.providerLabel,
    model: selectedModel.model,
    blockedDomains: [],
    reason: `Non-private casual turn eligible for ${selectedModel.providerLabel}.`,
  };
}

export function createInitialState(overrides = {}) {
  const base = {
    adapterMode: 'mock', // 'live' | 'mock'
    backendUrl: null,
    connected: false,
    lastEventAt: null,
    presence: {
      state: 'idle',
      previousState: 'idle',
      statusText: 'Curie is standing by (local-first).',
      activeTool: null,
      errorDetail: null,
      reducedMotion: false,
      alwaysOnTopPinned: true,
      compactMode: false,
    },
    flags: {
      wake_listening: false,
      pilot_enabled: false,
      cloud_fast_lane: false,
    },
    transcript: [
      {
        id: 'tx-welcome',
        speaker: 'curie',
        text: 'Presence HUD ready. Wake listening, Pilot, and Cloud Fast Lane are off by default.',
        timestamp: new Date().toISOString(),
        route: 'local',
        model: 'local-default',
      },
    ],
    wake: {
      enabled: false,
      wakePhrase: 'Curie',
      pushToTalkActive: false,
      listeningVisible: false,
      cloudAudioPolicy: 'forbidden_local_only',
      voiceIdEnrolled: false,
      ownerLabel: 'Owner (Yaser)',
      voiceprintPath: '~/.curie/voiceprints/owner.vp (0600, local only)',
      voiceprintUpdatedAt: null,
      enrollmentStep: 0,
      enrollmentSamples: [],
      enrollmentPhrases: [...ENROLLMENT_PHRASES],
      threshold: 0.78,
      lastVerification: null,
      rejectionLog: [],
    },
    pilot: {
      enabled: false,
      companionConnected: false,
      companionHost: 'macbook.tailnet.ts.net (unpaired)',
      channelTransport: 'authenticated_local_or_tailscale',
      ubuntuDirectControl: false,
      accessibilityGranted: false,
      visionConsentEnabled: false,
      dryRunMode: true,
      emergencyStopActive: false,
      appAllowlist: ['Notes', 'Calendar', 'Safari', 'Terminal'],
      pendingPlans: [
        {
          plan_id: 'pilot-demo-01',
          preview_id: 'a1b2c3d4e5f60718',
          payload_hash: 'sha256:9f4b2c7d8e1a6b3f',
          title: 'Open Calendar and draft tomorrow standup note',
          app: 'Notes',
          risk: 'mutating',
          requires_approval: true,
          uses_vision: false,
          dry_run: true,
          status: 'pending_approval',
          created_at: new Date().toISOString(),
          steps: [
            {
              index: 1,
              action: 'focus_app',
              target: 'Notes (AXApplication)',
              mutating: false,
              detail: 'Bring allowlisted app Notes to foreground via AXUIElement.',
            },
            {
              index: 2,
              action: 'type_text',
              target: 'AXTextArea ("Daily Standup")',
              mutating: true,
              detail: 'Insert 3 bullet points (screened: no passwords/cards).',
            },
          ],
        },
      ],
      auditLog: [
        {
          id: 'aud-init',
          timestamp: new Date().toISOString(),
          event: 'pilot_initialized',
          outcome: 'disabled_by_default',
          detail: 'Pilot defaults OFF with Dry-Run ON. Ubuntu server never claims direct Mac control.',
        },
      ],
    },
    cloud: {
      enabled: false,
      kill_switch: false,
      selected_providers: [],
      allowed_models: [...CLOUD_FAST_LANE_MODELS],
      rate_limited: false,
      activeDisclosure: {
        route: 'local',
        provider: 'Curie Local Runtime',
        model: 'local GGUF',
        disclosedAt: new Date().toISOString(),
        fallbackReason: null,
      },
      vaultStatus: {
        backend: 'curie_vault',
        plaintextFilesForbidden: true,
        keysConfigured: {
          nvidia_nim: false,
          openrouter: false,
        },
      },
      metrics: {
        localAvgMs: 420,
        localP95Ms: 780,
        cloudAvgMs: null,
        cloudP95Ms: null,
        cloudTurns: 0,
        localTurns: 1,
        rateLimitFallbacks: 0,
        privacyBlocks: 0,
      },
    },
  };

  return deepMerge(base, overrides);
}

function deepMerge(target, source) {
  if (!source || typeof source !== 'object') return target;
  const out = Array.isArray(target) ? [...target] : { ...target };
  for (const [k, v] of Object.entries(source)) {
    if (v && typeof v === 'object' && !Array.isArray(v) && target[k] && typeof target[k] === 'object' && !Array.isArray(target[k])) {
      out[k] = deepMerge(target[k], v);
    } else {
      out[k] = v;
    }
  }
  return out;
}

export class PresenceStore {
  constructor(initialOverrides = {}) {
    this._state = createInitialState(initialOverrides);
    this._listeners = new Set();
  }

  getState() {
    return this._state;
  }

  subscribe(listener) {
    this._listeners.add(listener);
    return () => this._listeners.delete(listener);
  }

  _emit(changeType) {
    for (const fn of this._listeners) {
      fn(this._state, changeType);
    }
  }

  setPresenceState(nextState, { statusText, activeTool = null, errorDetail = null } = {}) {
    if (!PRESENCE_STATES.includes(nextState)) {
      throw new Error(`Invalid presence state: ${nextState}`);
    }
    const prev = this._state.presence.state;
    this._state = {
      ...this._state,
      lastEventAt: new Date().toISOString(),
      presence: {
        ...this._state.presence,
        previousState: prev,
        state: nextState,
        statusText: statusText || PRESENCE_STATE_META[nextState].description,
        activeTool: nextState === 'tool_running' ? activeTool : null,
        errorDetail: nextState === 'error' ? errorDetail || 'Unexpected error' : null,
      },
      wake: {
        ...this._state.wake,
        listeningVisible: nextState === 'listening',
      },
    };
    this._emit('presence');
  }

  setReducedMotion(enabled) {
    this._state = {
      ...this._state,
      presence: {
        ...this._state.presence,
        reducedMotion: Boolean(enabled),
      },
    };
    this._emit('ui_prefs');
  }

  setAdapterMeta({ adapterMode, backendUrl, connected }) {
    this._state = {
      ...this._state,
      adapterMode: adapterMode || this._state.adapterMode,
      backendUrl: backendUrl !== undefined ? backendUrl : this._state.backendUrl,
      connected: connected !== undefined ? Boolean(connected) : this._state.connected,
      lastEventAt: new Date().toISOString(),
    };
    this._emit('adapter');
  }

  appendTranscript(entry) {
    const item = {
      id: entry.id || `tx-${Date.now()}-${Math.random().toString(16).slice(2, 6)}`,
      speaker: entry.speaker || 'curie',
      text: String(entry.text || '').trim(),
      timestamp: entry.timestamp || new Date().toISOString(),
      route: entry.route || 'local',
      model: entry.model || 'local-default',
      provider: entry.provider || null,
    };
    if (!item.text) return;
    const next = [...this._state.transcript, item].slice(-60);
    this._state = { ...this._state, transcript: next };
    this._emit('transcript');
  }

  setWakeConfig({ enabled, wakePhrase }) {
    const cleanedPhrase = wakePhrase !== undefined
      ? String(wakePhrase).trim().slice(0, 32) || 'Curie'
      : this._state.wake.wakePhrase;
    const nextEnabled = enabled !== undefined ? Boolean(enabled) : this._state.wake.enabled;
    this._state = {
      ...this._state,
      flags: { ...this._state.flags, wake_listening: nextEnabled },
      wake: {
        ...this._state.wake,
        enabled: nextEnabled,
        wakePhrase: cleanedPhrase,
        listeningVisible: nextEnabled && this._state.presence.state === 'listening',
      },
    };
    this._emit('wake');
  }

  recordEnrollmentSample({ phrase, durationMs = 1800, qualityScore = 0.91 }) {
    const idx = this._state.wake.enrollmentSamples.length;
    const sample = {
      index: idx + 1,
      phrase: phrase || this._state.wake.enrollmentPhrases[idx] || `Sample ${idx + 1}`,
      durationMs,
      qualityScore,
      capturedLocally: true,
      timestamp: new Date().toISOString(),
    };
    const samples = [...this._state.wake.enrollmentSamples, sample].slice(0, 3);
    const enrolled = samples.length >= 3;
    this._state = {
      ...this._state,
      wake: {
        ...this._state.wake,
        enrollmentSamples: samples,
        enrollmentStep: samples.length,
        voiceIdEnrolled: enrolled,
        voiceprintUpdatedAt: enrolled ? new Date().toISOString() : this._state.wake.voiceprintUpdatedAt,
      },
    };
    this._emit('wake');
    return { enrolled, sampleCount: samples.length };
  }

  resetVoiceprint() {
    this._state = {
      ...this._state,
      flags: { ...this._state.flags, wake_listening: false },
      wake: {
        ...this._state.wake,
        enabled: false,
        voiceIdEnrolled: false,
        voiceprintUpdatedAt: null,
        enrollmentStep: 0,
        enrollmentSamples: [],
        lastVerification: null,
      },
    };
    this._emit('wake');
  }

  recordSpeakerCheck({ speakerType, score, phraseHeard }) {
    const threshold = this._state.wake.threshold;
    const accepted =
      this._state.wake.voiceIdEnrolled &&
      speakerType === 'owner' &&
      Number(score) >= threshold;
    const reason = !this._state.wake.voiceIdEnrolled
      ? 'voiceprint_not_enrolled'
      : speakerType === 'media'
        ? 'media_playback_rejected'
        : speakerType !== 'owner'
          ? 'non_owner_voice_rejected'
          : Number(score) < threshold
            ? 'similarity_below_threshold'
            : 'owner_verified';

    const record = {
      timestamp: new Date().toISOString(),
      speakerType,
      score: Number(score),
      threshold,
      phraseHeard: phraseHeard || this._state.wake.wakePhrase,
      accepted,
      reason,
      cloudAudioSent: false,
    };

    const rejectionLog = accepted
      ? this._state.wake.rejectionLog
      : [record, ...this._state.wake.rejectionLog].slice(0, 20);

    this._state = {
      ...this._state,
      wake: {
        ...this._state.wake,
        lastVerification: record,
        rejectionLog,
      },
    };
    if (accepted) {
      this.setPresenceState('listening', {
        statusText: `Owner verified (${Math.round(score * 100)}%) via local wake "${record.phraseHeard}".`,
      });
    } else {
      this._emit('wake');
    }
    return record;
  }

  setPushToTalk(active) {
    const isActive = Boolean(active);
    this._state = {
      ...this._state,
      wake: {
        ...this._state.wake,
        pushToTalkActive: isActive,
        listeningVisible: isActive,
      },
    };
    this.setPresenceState(isActive ? 'listening' : 'idle', {
      statusText: isActive
        ? 'Push-to-Talk active (local audio capture only).'
        : 'Push-to-Talk released — standing by.',
    });
  }

  setPilotSettings(patch = {}) {
    const nextPilot = { ...this._state.pilot };
    if (patch.enabled !== undefined) {
      nextPilot.enabled = Boolean(patch.enabled) && !nextPilot.emergencyStopActive;
    }
    if (patch.dryRunMode !== undefined) nextPilot.dryRunMode = Boolean(patch.dryRunMode);
    if (patch.visionConsentEnabled !== undefined) {
      nextPilot.visionConsentEnabled = Boolean(patch.visionConsentEnabled);
    }
    if (Array.isArray(patch.appAllowlist)) {
      nextPilot.appAllowlist = [...new Set(patch.appAllowlist.map((a) => String(a).trim()).filter(Boolean))];
    }
    if (patch.companionConnected !== undefined) {
      nextPilot.companionConnected = Boolean(patch.companionConnected);
    }
    if (patch.accessibilityGranted !== undefined) {
      nextPilot.accessibilityGranted = Boolean(patch.accessibilityGranted);
    }
    this._state = {
      ...this._state,
      flags: { ...this._state.flags, pilot_enabled: nextPilot.enabled },
      pilot: nextPilot,
    };
    this._emit('pilot');
  }

  addPilotAudit(event, outcome, detail) {
    const entry = {
      id: `aud-${Date.now()}-${Math.random().toString(16).slice(2, 6)}`,
      timestamp: new Date().toISOString(),
      event,
      outcome,
      detail,
    };
    this._state = {
      ...this._state,
      pilot: {
        ...this._state.pilot,
        auditLog: [entry, ...this._state.pilot.auditLog].slice(0, 50),
      },
    };
    this._emit('pilot');
    return entry;
  }

  triggerEmergencyStop(reason = 'Owner triggered Emergency Stop') {
    const cancelledPlans = this._state.pilot.pendingPlans.map((p) =>
      p.status === 'pending_approval' || p.status === 'running'
        ? { ...p, status: 'aborted_emergency_stop' }
        : p
    );
    this._state = {
      ...this._state,
      flags: { ...this._state.flags, pilot_enabled: false },
      pilot: {
        ...this._state.pilot,
        enabled: false,
        emergencyStopActive: true,
        pendingPlans: cancelledPlans,
      },
    };
    this.addPilotAudit('emergency_stop', 'halted', reason);
    this.setPresenceState('idle', {
      statusText: 'Emergency Stop engaged — all Pilot actions halted.',
    });
  }

  clearEmergencyStop() {
    this._state = {
      ...this._state,
      pilot: {
        ...this._state.pilot,
        emergencyStopActive: false,
      },
    };
    this.addPilotAudit('emergency_stop_cleared', 'armed_off', 'Emergency stop cleared; Pilot remains OFF until explicitly enabled.');
  }

  decidePilotPlan(planId, decision, { expectedHash } = {}) {
    const plan = this._state.pilot.pendingPlans.find((p) => p.plan_id === planId);
    if (!plan) return { ok: false, error: 'Plan not found' };
    if (this._state.pilot.emergencyStopActive) {
      return { ok: false, error: 'Emergency Stop is active' };
    }
    if (expectedHash && expectedHash !== plan.payload_hash) {
      this.addPilotAudit('approval_hash_mismatch', 'rejected', `Hash mismatch on ${plan.plan_id}`);
      return { ok: false, error: 'Action preview hash mismatch' };
    }
    if (decision === 'approve') {
      if (!this._state.pilot.appAllowlist.includes(plan.app)) {
        this.addPilotAudit('allowlist_block', 'refused', `App "${plan.app}" is not in the Pilot allowlist.`);
        return { ok: false, error: `App "${plan.app}" is not allowlisted` };
      }
      if (plan.uses_vision && !this._state.pilot.visionConsentEnabled) {
        this.addPilotAudit('vision_consent_block', 'refused', `Plan ${plan.plan_id} requires vision consent.`);
        return { ok: false, error: 'Screenshot/vision consent is not enabled' };
      }
      const isDryRun = this._state.pilot.dryRunMode || !this._state.pilot.companionConnected;
      const nextStatus = isDryRun ? 'completed_dry_run' : 'approved_dispatched';
      this._state = {
        ...this._state,
        pilot: {
          ...this._state.pilot,
          pendingPlans: this._state.pilot.pendingPlans.map((p) =>
            p.plan_id === planId ? { ...p, status: nextStatus } : p
          ),
        },
      };
      this.addPilotAudit(
        'plan_approved',
        nextStatus,
        isDryRun
          ? `Dry-run simulated "${plan.title}" (${plan.preview_id}); no macOS UI mutated.`
          : `Dispatched approved plan "${plan.title}" (${plan.preview_id}) to Mac companion.`
      );
      this.setPresenceState('idle', {
        statusText: isDryRun
          ? `Dry-run completed for "${plan.title}".`
          : `Dispatched "${plan.title}" to Mac companion.`,
      });
      return { ok: true, status: nextStatus };
    }

    this._state = {
      ...this._state,
      pilot: {
        ...this._state.pilot,
        pendingPlans: this._state.pilot.pendingPlans.map((p) =>
          p.plan_id === planId ? { ...p, status: 'denied' } : p
        ),
      },
    };
    this.addPilotAudit('plan_denied', 'denied', `Owner denied "${plan.title}" (${plan.preview_id}).`);
    this.setPresenceState('idle', { statusText: `Denied Pilot plan "${plan.title}".` });
    return { ok: true, status: 'denied' };
  }

  setCloudSettings(patch = {}) {
    const nextCloud = { ...this._state.cloud };
    if (patch.kill_switch !== undefined) {
      nextCloud.kill_switch = Boolean(patch.kill_switch);
      if (nextCloud.kill_switch) nextCloud.enabled = false;
    }
    if (patch.enabled !== undefined) {
      nextCloud.enabled = Boolean(patch.enabled) && !nextCloud.kill_switch;
    }
    if (Array.isArray(patch.selected_providers)) {
      const valid = new Set(CLOUD_FAST_LANE_MODELS.map((m) => m.provider));
      nextCloud.selected_providers = [...new Set(patch.selected_providers.filter((p) => valid.has(p)))];
    }
    if (patch.rate_limited !== undefined) {
      nextCloud.rate_limited = Boolean(patch.rate_limited);
      if (nextCloud.rate_limited) {
        nextCloud.metrics = {
          ...nextCloud.metrics,
          rateLimitFallbacks: nextCloud.metrics.rateLimitFallbacks + 1,
        };
        nextCloud.activeDisclosure = {
          route: 'local_fallback',
          provider: 'Curie Local Runtime',
          model: 'local GGUF',
          disclosedAt: new Date().toISOString(),
          fallbackReason: 'Free cloud provider hit rate limit — fell back to local model.',
        };
      }
    }
    if (!nextCloud.enabled || nextCloud.kill_switch) {
      nextCloud.activeDisclosure = {
        route: 'local',
        provider: 'Curie Local Runtime',
        model: 'local GGUF',
        disclosedAt: new Date().toISOString(),
        fallbackReason: nextCloud.kill_switch ? 'Cloud Fast Lane kill switch engaged.' : null,
      };
    }
    this._state = {
      ...this._state,
      flags: { ...this._state.flags, cloud_fast_lane: nextCloud.enabled },
      cloud: nextCloud,
    };
    this._emit('cloud');
  }

  recordCloudRouteResult(result, latencyMs = 310) {
    const m = { ...this._state.cloud.metrics };
    if (result.route === 'cloud_fast_lane') {
      m.cloudTurns += 1;
      m.cloudAvgMs = m.cloudAvgMs == null ? latencyMs : Math.round((m.cloudAvgMs + latencyMs) / 2);
      m.cloudP95Ms = Math.max(m.cloudP95Ms || 0, Math.round(latencyMs * 1.25));
    } else {
      m.localTurns += 1;
      m.localAvgMs = Math.round((m.localAvgMs + latencyMs) / 2);
      if (result.blockedDomains?.some((d) => PRIVACY_PROTECTED_DOMAINS.some((p) => p.id === d))) {
        m.privacyBlocks += 1;
      }
    }
    this._state = {
      ...this._state,
      cloud: {
        ...this._state.cloud,
        metrics: m,
        activeDisclosure: {
          route: result.route,
          provider: result.provider || 'Curie Local Runtime',
          model: result.model || 'local GGUF',
          disclosedAt: new Date().toISOString(),
          fallbackReason: result.route === 'cloud_fast_lane' ? null : result.reason,
        },
      },
    };
    this._emit('cloud');
  }

  applyBackendSnapshot(snapshot) {
    if (!snapshot || typeof snapshot !== 'object') return;
    this._state = deepMerge(this._state, snapshot);
    this._state.lastEventAt = new Date().toISOString();
    this._emit('snapshot');
  }
}
