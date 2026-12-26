import {
  PRESENCE_STATES,
  PRESENCE_STATE_META,
  PresenceStore,
} from './state.js';
import {
  COMPANION_V1_ENDPOINTS,
  CONTRACT_ENDPOINTS,
  CONTRACT_EVENTS,
  PresenceContractAdapter,
} from './contract_adapter.js';
import { renderOrbMarkup } from './orb_renderer.js';
import { captureLocalPcm16Snippet } from './audio_capture.js';

const osReducedMotion =
  typeof window !== 'undefined' &&
  typeof window.matchMedia === 'function' &&
  window.matchMedia('(prefers-reduced-motion: reduce)').matches;

const store = new PresenceStore({
  presence: { reducedMotion: osReducedMotion },
});
const adapter = new PresenceContractAdapter(store);

const $ = (id) => document.getElementById(id);

function escapeHtml(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function fmtTime(iso) {
  if (!iso) return '';
  try {
    return new Date(iso).toLocaleTimeString([], {
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    });
  } catch {
    return '';
  }
}

function render(state) {
  document.body.dataset.reducedMotion = String(Boolean(state.presence.reducedMotion));

  // HUD dock & Orb
  const meta = PRESENCE_STATE_META[state.presence.state] || PRESENCE_STATE_META.idle;
  $('orb-container').innerHTML = renderOrbMarkup(state.presence.state, {
    reducedMotion: state.presence.reducedMotion,
    size: 72,
  });
  $('state-badge').textContent = `${meta.badgeIcon} ${meta.shortLabel}`;
  $('state-badge').style.borderColor = meta.accent;
  $('hud-status-text').textContent = state.presence.statusText;
  $('listening-badge').hidden = !state.wake.listeningVisible;

  const adapterBadge = $('adapter-badge');
  adapterBadge.textContent =
    state.adapterMode === 'live'
      ? state.connected
        ? 'Live Backend'
        : 'Live (Reconnecting)'
      : 'Mock / Dry-Run Adapter';

  const disc = state.cloud.activeDisclosure;
  $('provider-disclosure-pill').textContent = `Route: ${disc.route.toUpperCase()} · ${disc.provider} (${disc.model})`;
  $('flags-summary-pill').textContent =
    `Flags: Wake ${state.flags.wake_listening ? 'ON' : 'OFF'} · Pilot ${state.flags.pilot_enabled ? 'ON' : 'OFF'} · Cloud ${state.flags.cloud_fast_lane ? 'ON' : 'OFF'}`;

  const btnPtt = $('btn-ptt');
  btnPtt.setAttribute('aria-pressed', String(state.wake.pushToTalkActive));
  btnPtt.textContent = state.wake.pushToTalkActive ? 'Stop Push-to-Talk' : 'Push-to-Talk';

  const btnMotion = $('btn-reduced-motion');
  btnMotion.setAttribute('aria-pressed', String(state.presence.reducedMotion));
  btnMotion.textContent = state.presence.reducedMotion ? 'Motion: Reduced' : 'Motion: Full';

  // State switcher
  $('state-switcher').innerHTML = PRESENCE_STATES.map((st) => {
    const m = PRESENCE_STATE_META[st];
    const active = state.presence.state === st;
    return `<button type="button" class="state-btn" data-presence-state="${st}" aria-pressed="${active}">
      ${escapeHtml(m.badgeIcon)} ${escapeHtml(m.label)}
    </button>`;
  }).join('');

  // Transcript
  $('transcript-list').innerHTML = state.transcript
    .slice(-15)
    .map(
      (item) => `<div class="tx-row">
        <div class="tx-meta">
          <span>${escapeHtml(item.speaker.toUpperCase())} · ${escapeHtml(item.route)}${item.provider ? ` (${escapeHtml(item.provider)})` : ''}</span>
          <span>${escapeHtml(fmtTime(item.timestamp))}</span>
        </div>
        <div>${escapeHtml(item.text)}</div>
      </div>`
    )
    .join('');

  // Wake & Voice ID tab
  const wakeToggle = $('toggle-wake-enabled');
  wakeToggle.checked = state.wake.enabled;
  wakeToggle.disabled = !state.wake.voiceIdEnrolled;
  if ($('input-wake-phrase') !== document.activeElement) {
    $('input-wake-phrase').value = state.wake.wakePhrase;
  }
  $('voiceprint-path').textContent = state.wake.voiceprintPath;
  $('voiceprint-status').textContent = state.wake.voiceIdEnrolled
    ? `Enrolled (${state.wake.ownerLabel}) · local owner-only`
    : 'Not enrolled — record 3 phrases before enabling wake listening';
  $('voiceprint-threshold').textContent = `${Math.round(state.wake.threshold * 100)}%`;
  $('enroll-progress-pill').textContent = `${state.wake.enrollmentSamples.length} / 3 phrases`;

  $('enrollment-phrases').innerHTML = state.wake.enrollmentPhrases
    .map((phrase, idx) => {
      const done = idx < state.wake.enrollmentSamples.length;
      return `<li class="${done ? 'captured' : ''}">
        ${done ? '✓ ' : ''}"${escapeHtml(phrase)}"
      </li>`;
    })
    .join('');

  $('btn-record-phrase').disabled = state.wake.enrollmentSamples.length >= 3;
  if (state.wake.lastVerification) {
    const v = state.wake.lastVerification;
    const el = $('wake-verify-result');
    el.className = `callout ${v.accepted ? 'ok' : 'refused'}`;
    el.textContent = v.accepted
      ? `Accepted: ${v.speakerType} matched "${v.phraseHeard}" (${Math.round(v.score * 100)}% >= ${Math.round(v.threshold * 100)}%). Cloud audio sent: false.`
      : `Rejected (${v.reason}): ${v.speakerType} (${Math.round(v.score * 100)}%). Cloud audio sent: false.`;
  }
  $('wake-rejection-log').innerHTML = state.wake.rejectionLog.length
    ? state.wake.rejectionLog
        .map(
          (r) =>
            `<li>[${escapeHtml(fmtTime(r.timestamp))}] Rejected <strong>${escapeHtml(r.speakerType)}</strong> (${Math.round(r.score * 100)}%) — ${escapeHtml(r.reason)}</li>`
        )
        .join('')
    : '<li>No rejected speakers or media audio logged yet.</li>';

  // Pilot tab
  $('estop-banner').hidden = !state.pilot.emergencyStopActive;
  const pilotToggle = $('toggle-pilot-enabled');
  pilotToggle.checked = state.pilot.enabled;
  pilotToggle.disabled = state.pilot.emergencyStopActive;
  $('toggle-pilot-dryrun').checked = state.pilot.dryRunMode;
  $('toggle-pilot-vision').checked = state.pilot.visionConsentEnabled;
  $('pilot-channel-pill').textContent = state.pilot.companionConnected
    ? `Companion Paired · ${state.pilot.companionHost}`
    : `Companion Unpaired · Dry-Run Only`;

  $('allowlist-chips').innerHTML = state.pilot.appAllowlist
    .map(
      (app) => `<span class="app-chip">
        ${escapeHtml(app)}
        <button type="button" data-remove-app="${escapeHtml(app)}" aria-label="Remove ${escapeHtml(app)} from allowlist">✕</button>
      </span>`
    )
    .join('');

  $('pilot-plans-list').innerHTML = state.pilot.pendingPlans
    .map((plan) => {
      const canAct = plan.status === 'pending_approval' && !state.pilot.emergencyStopActive;
      const stepsHtml = (plan.steps || [])
        .map(
          (s) =>
            `<li><strong>${escapeHtml(s.action)}</strong> on <code>${escapeHtml(s.target)}</code> — ${escapeHtml(s.detail)} ${s.mutating ? '<span class="pill pill-warn">mutating</span>' : ''}</li>`
        )
        .join('');
      return `<div class="plan-card ${escapeHtml(plan.status)}">
        <div class="card-head">
          <strong>${escapeHtml(plan.title)}</strong>
          <span class="pill">${escapeHtml(plan.status)}</span>
        </div>
        <div class="subtle-tag">
          App: <strong>${escapeHtml(plan.app)}</strong> · Preview: <code>${escapeHtml(plan.preview_id)}</code> · Hash: <code>${escapeHtml(plan.payload_hash)}</code>
        </div>
        <ol class="plan-steps">${stepsHtml}</ol>
        ${
          canAct
            ? `<div class="btn-row">
                <button type="button" class="btn btn-primary btn-sm" data-approve-plan="${escapeHtml(plan.plan_id)}" data-plan-hash="${escapeHtml(plan.payload_hash)}">
                  ${state.pilot.dryRunMode ? 'Approve (Dry-Run)' : 'Approve & Dispatch'}
                </button>
                <button type="button" class="btn btn-ghost btn-sm" data-deny-plan="${escapeHtml(plan.plan_id)}">Deny</button>
              </div>`
            : ''
        }
      </div>`;
    })
    .join('');

  $('pilot-audit-log').innerHTML = state.pilot.auditLog
    .map(
      (a) =>
        `<li>[${escapeHtml(fmtTime(a.timestamp))}] <strong>${escapeHtml(a.event)}</strong> (${escapeHtml(a.outcome)}) — ${escapeHtml(a.detail)}</li>`
    )
    .join('');

  // Cloud Fast Lane tab
  const ksBtn = $('btn-cloud-killswitch');
  ksBtn.setAttribute('aria-pressed', String(state.cloud.kill_switch));
  ksBtn.textContent = state.cloud.kill_switch ? 'Kill Switch: ENGAGED' : 'Kill Switch: OFF';

  const cloudToggle = $('toggle-cloud-enabled');
  cloudToggle.checked = state.cloud.enabled;
  cloudToggle.disabled = state.cloud.kill_switch;

  $('chk-provider-nvidia').checked = state.cloud.selected_providers.includes('nvidia_nim');
  $('chk-provider-openrouter').checked = state.cloud.selected_providers.includes('openrouter');

  const vk = state.cloud.vaultStatus.keysConfigured;
  $('vault-keys-status').textContent =
    `Vault keys configured: NVIDIA (${vk.nvidia_nim ? 'configured in vault' : 'not configured'}) · OpenRouter (${vk.openrouter ? 'configured in vault' : 'not configured'})`;

  $('cloud-route-pill').textContent = disc.route.toUpperCase();
  $('cloud-disclosure-box').innerHTML = `Active disclosure: <strong>${escapeHtml(disc.provider)}</strong> (<code>${escapeHtml(disc.model)}</code>)${
    disc.fallbackReason ? `<br /><small>${escapeHtml(disc.fallbackReason)}</small>` : ''
  }`;

  const m = state.cloud.metrics;
  $('metric-local-latency').textContent = `${m.localAvgMs ?? '—'} / ${m.localP95Ms ?? '—'} ms`;
  $('metric-cloud-latency').textContent =
    m.cloudAvgMs != null ? `${m.cloudAvgMs} / ${m.cloudP95Ms} ms` : '— (no cloud turns)';
  $('metric-privacy-blocks').textContent = String(m.privacyBlocks);
  $('metric-fallbacks').textContent = String(m.rateLimitFallbacks);

  // Contract tab
  $('contract-mode-pill').textContent = adapter.isCompanionV1
    ? 'Live Companion v1 (BFF)'
    : state.adapterMode === 'live'
      ? 'Live Backend'
      : 'Isolated Mock Adapter';
  $('contract-json').textContent = JSON.stringify(
    {
      adapterMode: state.adapterMode,
      protocol: adapter.isCompanionV1 ? 'companion_v1_bff' : 'standalone_presence',
      backendUrl: state.backendUrl,
      endpoints: adapter.isCompanionV1 ? COMPANION_V1_ENDPOINTS : CONTRACT_ENDPOINTS,
      events: CONTRACT_EVENTS,
      feature_flags: state.flags,
      presence_state: state.presence.state,
    },
    null,
    2
  );
}

function activateTab(tabName) {
  document.querySelectorAll('[role="tab"]').forEach((btn) => {
    const selected = btn.dataset.tab === tabName;
    btn.classList.toggle('active', selected);
    btn.setAttribute('aria-selected', String(selected));
  });
  document.querySelectorAll('[role="tabpanel"]').forEach((panel) => {
    const show = panel.id === `panel-${tabName}`;
    panel.hidden = !show;
    panel.classList.toggle('active', show);
  });
}

function bindEvents() {
  // Tabs + arrow navigation
  const tabs = Array.from(document.querySelectorAll('[role="tab"]'));
  tabs.forEach((btn, idx) => {
    btn.addEventListener('click', () => activateTab(btn.dataset.tab));
    btn.addEventListener('keydown', (e) => {
      if (e.key === 'ArrowRight') {
        e.preventDefault();
        const next = tabs[(idx + 1) % tabs.length];
        next.focus();
        activateTab(next.dataset.tab);
      } else if (e.key === 'ArrowLeft') {
        e.preventDefault();
        const prev = tabs[(idx - 1 + tabs.length) % tabs.length];
        prev.focus();
        activateTab(prev.dataset.tab);
      }
    });
  });

  // Quick HUD toolbar
  $('btn-ptt').addEventListener('click', () => {
    const active = !store.getState().wake.pushToTalkActive;
    store.setPushToTalk(active);
  });
  $('btn-estop-hud').addEventListener('click', () => {
    adapter.triggerEmergencyStop('Owner clicked HUD Emergency Stop');
  });
  $('btn-clear-estop').addEventListener('click', () => {
    adapter.clearEmergencyStop();
  });
  $('btn-reduced-motion').addEventListener('click', () => {
    store.setReducedMotion(!store.getState().presence.reducedMotion);
  });
  $('btn-compact-hud').addEventListener('click', () => {
    const compact = document.body.classList.toggle('compact-hud');
    $('btn-compact-hud').setAttribute('aria-pressed', String(compact));
  });

  const dialog = $('shortcuts-dialog');
  $('btn-shortcuts').addEventListener('click', () => dialog.showModal());
  $('btn-close-shortcuts').addEventListener('click', () => dialog.close());

  $('btn-clear-transcript').addEventListener('click', () => {
    store.applyBackendSnapshot({ transcript: [] });
  });

  // Presence state switcher
  $('state-switcher').addEventListener('click', (e) => {
    const btn = e.target.closest('[data-presence-state]');
    if (!btn) return;
    const st = btn.dataset.presenceState;
    adapter.transitionPresence(st, {
      activeTool: st === 'tool_running' ? 'pilot.dry_run_preview' : null,
      errorDetail: st === 'error' ? 'Sample transport error (dismiss by returning to Idle).' : null,
    });
  });

  // Wake & Voice ID controls
  $('toggle-wake-enabled').addEventListener('change', (e) => {
    adapter.updateWakeConfig({ enabled: e.target.checked });
  });
  $('wake-phrase-form').addEventListener('submit', (e) => {
    e.preventDefault();
    adapter.updateWakeConfig({ wakePhrase: $('input-wake-phrase').value });
  });
  $('btn-record-phrase').addEventListener('click', async () => {
    const st = store.getState().wake;
    const phrase = st.enrollmentPhrases[st.enrollmentSamples.length];
    const audio = await captureLocalPcm16Snippet({ durationMs: 1200 });
    const payload = {
      phrase,
      durationMs: audio.captured ? audio.durationMs : 1750,
      qualityScore: 0.92,
    };
    if (audio.captured) {
      payload.pcm16_b64 = audio.pcm16_b64;
      payload.sampleRateHz = audio.sampleRateHz;
    }
    adapter.captureEnrollmentSample(payload);
  });
  $('btn-reset-voiceprint').addEventListener('click', () => {
    adapter.resetVoiceprint();
  });
  $('btn-test-owner').addEventListener('click', () => {
    adapter.verifySpeakerSample({
      speakerType: 'owner',
      score: 0.91,
      phraseHeard: store.getState().wake.wakePhrase,
    });
  });
  $('btn-test-other').addEventListener('click', () => {
    adapter.verifySpeakerSample({
      speakerType: 'unknown_speaker',
      score: 0.34,
      phraseHeard: store.getState().wake.wakePhrase,
    });
  });
  $('btn-test-media').addEventListener('click', () => {
    adapter.verifySpeakerSample({
      speakerType: 'media',
      score: 0.22,
      phraseHeard: store.getState().wake.wakePhrase,
    });
  });

  // Pilot controls
  $('toggle-pilot-enabled').addEventListener('change', (e) => {
    adapter.updatePilotConfig({ enabled: e.target.checked });
  });
  $('toggle-pilot-dryrun').addEventListener('change', (e) => {
    adapter.updatePilotConfig({ dryRunMode: e.target.checked });
  });
  $('toggle-pilot-vision').addEventListener('change', (e) => {
    adapter.updatePilotConfig({ visionConsentEnabled: e.target.checked });
  });
  $('allowlist-form').addEventListener('submit', (e) => {
    e.preventDefault();
    const val = $('input-allow-app').value.trim();
    if (!val) return;
    const current = store.getState().pilot.appAllowlist;
    adapter.updatePilotConfig({ appAllowlist: [...current, val] });
    $('input-allow-app').value = '';
  });
  $('allowlist-chips').addEventListener('click', (e) => {
    const btn = e.target.closest('[data-remove-app]');
    if (!btn) return;
    const target = btn.dataset.removeApp;
    const next = store.getState().pilot.appAllowlist.filter((a) => a !== target);
    adapter.updatePilotConfig({ appAllowlist: next });
  });
  $('sensitive-check-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const verdict = await adapter.checkSensitiveInput({
      text: $('input-sensitive-text').value,
      targetRole: $('select-ax-role').value,
    });
    const el = $('sensitive-check-result');
    el.className = `callout ${verdict.refused ? 'refused' : 'ok'}`;
    el.textContent = verdict.message;
  });
  $('pilot-plans-list').addEventListener('click', (e) => {
    const state = store.getState();
    const approveBtn = e.target.closest('[data-approve-plan]');
    if (approveBtn) {
      const planId = approveBtn.dataset.approvePlan;
      const plan = state.pilot.pendingPlans.find((p) => p.plan_id === planId);
      adapter.approvePilotPlan(planId, approveBtn.dataset.planHash, {
        approvalToken: plan?.approval_token || null,
        screenshotConsent: Boolean(state.pilot.visionConsentEnabled),
        textConsent: true,
      });
      return;
    }
    const denyBtn = e.target.closest('[data-deny-plan]');
    if (denyBtn) {
      const planId = denyBtn.dataset.denyPlan;
      const plan = state.pilot.pendingPlans.find((p) => p.plan_id === planId);
      adapter.denyPilotPlan(planId, {
        payloadHash: plan?.payload_hash || '',
        approvalToken: plan?.approval_token || null,
      });
    }
  });

  // Cloud Fast Lane controls
  $('btn-cloud-killswitch').addEventListener('click', () => {
    adapter.toggleCloudKillSwitch(!store.getState().cloud.kill_switch);
  });
  $('toggle-cloud-enabled').addEventListener('change', (e) => {
    adapter.updateCloudConfig({ enabled: e.target.checked });
  });
  const syncProviders = () => {
    const providers = [];
    if ($('chk-provider-nvidia').checked) providers.push('nvidia_nim');
    if ($('chk-provider-openrouter').checked) providers.push('openrouter');
    adapter.updateCloudConfig({ selected_providers: providers });
  };
  $('chk-provider-nvidia').addEventListener('change', syncProviders);
  $('chk-provider-openrouter').addEventListener('change', syncProviders);
  $('btn-sim-ratelimit').addEventListener('click', () => {
    adapter.updateCloudConfig({ rate_limited: true });
  });
  $('privacy-test-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const prompt = $('input-privacy-prompt').value.trim();
    const contextFlags = {};
    document.querySelectorAll('#privacy-test-form input[name="ctx"]:checked').forEach((chk) => {
      contextFlags[chk.value] = true;
    });
    const verdict = await adapter.evaluateCloudRoute(prompt, contextFlags);
    const el = $('privacy-test-result');
    el.className = `callout ${verdict.eligible ? 'ok' : ''}`;
    el.textContent = `${verdict.route.toUpperCase()}: ${verdict.reason}`;
  });

  // Global keyboard shortcuts
  window.addEventListener('keydown', (e) => {
    const inField = ['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement?.tagName);
    if (e.altKey && e.code === 'Space') {
      e.preventDefault();
      store.setPushToTalk(!store.getState().wake.pushToTalkActive);
      return;
    }
    if ((e.ctrlKey || e.metaKey) && e.shiftKey && e.key === '.') {
      e.preventDefault();
      adapter.triggerEmergencyStop('Owner pressed Emergency Stop shortcut');
      return;
    }
    if (inField) return;
    if (e.key === '1') activateTab('wake');
    else if (e.key === '2') activateTab('pilot');
    else if (e.key === '3') activateTab('cloud');
    else if (e.key === '4') activateTab('contract');
    else if (e.key.toLowerCase() === 'r') store.setReducedMotion(!store.getState().presence.reducedMotion);
    else if (e.key === '?') dialog.showModal();
  });
}

store.subscribe(render);
bindEvents();
render(store.getState());
adapter.bootstrap();
