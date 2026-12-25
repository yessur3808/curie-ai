//! Thread-safe Presence, Wake/Voice ID, Pilot, and Cloud Fast Lane state store.

use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::mpsc::{self, Receiver, SyncSender};
use std::sync::{Arc, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

use crate::guards::{contains_forbidden_secret_field, validate_backend_url};
use crate::json::JsonValue;
use crate::macos::probe_host_platform;
use crate::voice_dsp::{
    decode_base64, extract_voice_embedding, pcm16_le_bytes_to_samples, VoiceEmbedding,
    VoiceprintProfile,
};

#[cfg(unix)]
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};

pub const PRESENCE_STATES: &[&str] = &[
    "idle",
    "listening",
    "thinking",
    "speaking",
    "tool_running",
    "approval_needed",
    "error",
];

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum StateError {
    BadRequest(String),
    Forbidden(String),
}

impl StateError {
    pub fn status_code(&self) -> u16 {
        match self {
            Self::BadRequest(_) => 400,
            Self::Forbidden(_) => 403,
        }
    }

    pub fn message(&self) -> &str {
        match self {
            Self::BadRequest(msg) | Self::Forbidden(msg) => msg,
        }
    }
}

pub fn now_iso_utc() -> String {
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    format_unix_rfc3339(secs)
}

fn format_unix_rfc3339(unix_secs: u64) -> String {
    let days = (unix_secs / 86_400) as i64;
    let rem = unix_secs % 86_400;
    let hour = rem / 3600;
    let minute = (rem % 3600) / 60;
    let second = rem % 60;
    // Civil date from days since 1970-01-01 (Howard Hinnant's algorithm)
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = y + if m <= 2 { 1 } else { 0 };
    format!("{year:04}-{m:02}-{d:02}T{hour:02}:{minute:02}:{second:02}Z")
}

#[derive(Debug, Clone)]
struct EnrollmentSample {
    index: usize,
    phrase: String,
    duration_ms: i64,
    quality_score: f64,
    timestamp: String,
}

#[derive(Debug, Clone)]
struct VerificationRecord {
    timestamp: String,
    speaker_type: String,
    score: f64,
    threshold: f64,
    phrase_heard: String,
    accepted: bool,
    reason: String,
}

#[derive(Debug, Clone)]
struct PilotStep {
    index: usize,
    action: String,
    target: String,
    mutating: bool,
    detail: String,
}

#[derive(Debug, Clone)]
struct PilotPlan {
    plan_id: String,
    preview_id: String,
    payload_hash: String,
    title: String,
    app: String,
    risk: String,
    requires_approval: bool,
    uses_vision: bool,
    dry_run: bool,
    status: String,
    created_at: String,
    steps: Vec<PilotStep>,
}

#[derive(Debug, Clone)]
struct AuditEntry {
    id: String,
    timestamp: String,
    event: String,
    outcome: String,
    detail: String,
}

#[derive(Debug)]
struct InnerState {
    adapter_mode: String,
    backend_url: Option<String>,
    last_event_at: String,
    state_dir: PathBuf,
    // Presence
    presence_state: String,
    previous_state: String,
    status_text: String,
    active_tool: Option<String>,
    error_detail: Option<String>,
    reduced_motion: bool,
    // Wake & Voice ID
    wake_enabled: bool,
    wake_phrase: String,
    push_to_talk_active: bool,
    listening_visible: bool,
    voice_id_enrolled: bool,
    owner_label: String,
    voiceprint_updated_at: Option<String>,
    enrollment_samples: Vec<EnrollmentSample>,
    enrollment_embeddings: Vec<VoiceEmbedding>,
    voiceprint_profile: Option<VoiceprintProfile>,
    threshold: f64,
    last_verification: Option<VerificationRecord>,
    rejection_log: Vec<VerificationRecord>,
    // Pilot
    pilot_enabled: bool,
    companion_connected: bool,
    companion_host: String,
    ubuntu_direct_control: bool,
    accessibility_granted: bool,
    vision_consent_enabled: bool,
    dry_run_mode: bool,
    emergency_stop_active: bool,
    app_allowlist: Vec<String>,
    pending_plans: Vec<PilotPlan>,
    audit_log: Vec<AuditEntry>,
    audit_seq: u64,
    // Cloud Fast Lane
    cloud_enabled: bool,
    cloud_kill_switch: bool,
    selected_providers: Vec<String>,
    rate_limited: bool,
    disclosure_route: String,
    disclosure_provider: String,
    disclosure_model: String,
    disclosure_at: String,
    disclosure_fallback: Option<String>,
    local_avg_ms: i64,
    local_p95_ms: i64,
    cloud_avg_ms: Option<i64>,
    cloud_p95_ms: Option<i64>,
    cloud_turns: i64,
    local_turns: i64,
    rate_limit_fallbacks: i64,
    privacy_blocks: i64,
    // Subscribers
    subscribers: Vec<SyncSender<String>>,
}

#[derive(Clone)]
pub struct PresenceStore {
    inner: Arc<Mutex<InnerState>>,
}

impl PresenceStore {
    pub fn new(
        state_dir: PathBuf,
        backend_url: Option<&str>,
        reduced_motion: bool,
    ) -> Result<Self, String> {
        let validated_backend = match backend_url {
            Some(url) if !url.trim().is_empty() => Some(validate_backend_url(url)?),
            _ => None,
        };
        let host = probe_host_platform();
        let now = now_iso_utc();
        let adapter_mode = if validated_backend.is_some() {
            "live".to_string()
        } else {
            "mock".to_string()
        };

        let inner = InnerState {
            adapter_mode,
            backend_url: validated_backend,
            last_event_at: now.clone(),
            state_dir,
            presence_state: "idle".to_string(),
            previous_state: "idle".to_string(),
            status_text: "Curie is standing by (Rust runtime, zero idle CPU burn).".to_string(),
            active_tool: None,
            error_detail: None,
            reduced_motion,
            wake_enabled: false,
            wake_phrase: "Curie".to_string(),
            push_to_talk_active: false,
            listening_visible: false,
            voice_id_enrolled: false,
            owner_label: "Owner".to_string(),
            voiceprint_updated_at: None,
            enrollment_samples: Vec::new(),
            enrollment_embeddings: Vec::new(),
            voiceprint_profile: None,
            threshold: 0.78,
            last_verification: None,
            rejection_log: Vec::new(),
            pilot_enabled: false,
            companion_connected: host.is_macos_companion,
            companion_host: if host.is_macos_companion {
                "local-macos-companion".to_string()
            } else {
                "macbook.tailnet.ts.net (unpaired)".to_string()
            },
            ubuntu_direct_control: host.ubuntu_direct_control,
            accessibility_granted: host.accessibility_granted,
            vision_consent_enabled: false,
            dry_run_mode: true,
            emergency_stop_active: false,
            app_allowlist: vec![
                "Notes".to_string(),
                "Calendar".to_string(),
                "Safari".to_string(),
                "Terminal".to_string(),
            ],
            pending_plans: vec![PilotPlan {
                plan_id: "pilot-demo-01".to_string(),
                preview_id: "preview-demo-0001".to_string(),
                payload_hash: "sha256:demo-plan-0001".to_string(),
                title: "Open Calendar and draft tomorrow standup note".to_string(),
                app: "Notes".to_string(),
                risk: "mutating".to_string(),
                requires_approval: true,
                uses_vision: false,
                dry_run: true,
                status: "pending_approval".to_string(),
                created_at: now.clone(),
                steps: vec![
                    PilotStep {
                        index: 1,
                        action: "focus_app".to_string(),
                        target: "Notes (AXApplication)".to_string(),
                        mutating: false,
                        detail: "Bring allowlisted app Notes to foreground via AXUIElement."
                            .to_string(),
                    },
                    PilotStep {
                        index: 2,
                        action: "type_text".to_string(),
                        target: "AXTextArea (\"Daily Standup\")".to_string(),
                        mutating: true,
                        detail: "Insert 3 bullet points (screened: no passwords/cards).".to_string(),
                    },
                ],
            }],
            audit_log: vec![AuditEntry {
                id: "aud-init".to_string(),
                timestamp: now.clone(),
                event: "pilot_initialized".to_string(),
                outcome: "disabled_by_default".to_string(),
                detail: "Pilot defaults OFF with Dry-Run ON. Ubuntu host never claims direct macOS control.".to_string(),
            }],
            audit_seq: 1,
            cloud_enabled: false,
            cloud_kill_switch: false,
            selected_providers: Vec::new(),
            rate_limited: false,
            disclosure_route: "local".to_string(),
            disclosure_provider: "Curie Local Runtime".to_string(),
            disclosure_model: "local GGUF".to_string(),
            disclosure_at: now,
            disclosure_fallback: None,
            local_avg_ms: 420,
            local_p95_ms: 780,
            cloud_avg_ms: None,
            cloud_p95_ms: None,
            cloud_turns: 0,
            local_turns: 1,
            rate_limit_fallbacks: 0,
            privacy_blocks: 0,
            subscribers: Vec::new(),
        };

        Ok(Self {
            inner: Arc::new(Mutex::new(inner)),
        })
    }

    pub fn subscribe(&self) -> Receiver<String> {
        let (tx, rx) = mpsc::sync_channel(64);
        if let Ok(mut guard) = self.inner.lock() {
            guard.subscribers.push(tx);
        }
        rx
    }

    pub fn snapshot_json(&self) -> JsonValue {
        let guard = self.inner.lock().expect("presence state lock poisoned");
        build_snapshot(&guard)
    }

    pub fn transition_presence(&self, payload: &JsonValue) -> Result<JsonValue, StateError> {
        let next_state = payload
            .get("state")
            .and_then(JsonValue::as_str)
            .map(str::trim)
            .unwrap_or("");
        if !PRESENCE_STATES.contains(&next_state) {
            return Err(StateError::BadRequest(format!(
                "Unsupported presence state: {next_state}"
            )));
        }

        let mut guard = self.inner.lock().expect("presence state lock poisoned");
        guard.previous_state = guard.presence_state.clone();
        guard.presence_state = next_state.to_string();
        if let Some(text) = payload.get("statusText").and_then(JsonValue::as_str) {
            if !text.trim().is_empty() {
                guard.status_text = text.chars().take(240).collect();
            }
        }
        guard.active_tool = if next_state == "tool_running" {
            payload
                .get("activeTool")
                .and_then(JsonValue::as_str)
                .map(|s| s.chars().take(120).collect())
        } else {
            None
        };
        guard.error_detail = if next_state == "error" {
            payload
                .get("errorDetail")
                .and_then(JsonValue::as_str)
                .map(|s| s.chars().take(240).collect())
        } else {
            None
        };
        guard.listening_visible = next_state == "listening";
        let res = build_presence_json(&guard);
        broadcast_locked(&mut guard, "presence.state", res.clone());
        Ok(res)
    }

    pub fn update_wake_config(&self, payload: &JsonValue) -> Result<JsonValue, StateError> {
        let mut guard = self.inner.lock().expect("presence state lock poisoned");
        if let Some(phrase) = payload.get("wakePhrase").and_then(JsonValue::as_str) {
            let cleaned: String = phrase.trim().chars().take(32).collect();
            guard.wake_phrase = if cleaned.is_empty() {
                "Curie".to_string()
            } else {
                cleaned
            };
        }
        if let Some(want_enabled) = payload.get("enabled").and_then(JsonValue::as_bool) {
            if want_enabled && !guard.voice_id_enrolled {
                return Err(StateError::BadRequest(
                    "Cannot enable wake listening before local owner Voice ID enrollment"
                        .to_string(),
                ));
            }
            guard.wake_enabled = want_enabled;
        }
        let wake = build_wake_json(&guard);
        let flags = build_flags_json(&guard);
        broadcast_locked(
            &mut guard,
            "snapshot",
            JsonValue::object([("wake", wake.clone()), ("flags", flags)]),
        );
        Ok(wake)
    }

    pub fn record_wake_enrollment(&self, payload: &JsonValue) -> Result<JsonValue, StateError> {
        let mut guard = self.inner.lock().expect("presence state lock poisoned");
        let phrase: String = payload
            .get("phrase")
            .and_then(JsonValue::as_str)
            .unwrap_or("")
            .chars()
            .take(120)
            .collect();
        let duration_ms = payload
            .get("durationMs")
            .and_then(JsonValue::as_f64)
            .map(|n| n as i64)
            .unwrap_or(1750);
        let quality_score = payload
            .get("qualityScore")
            .and_then(JsonValue::as_f64)
            .unwrap_or(0.92);

        let sample_rate_hz = payload
            .get("sampleRateHz")
            .and_then(JsonValue::as_f64)
            .map(|n| n as u32)
            .unwrap_or(16_000);
        if let Some(pcm_b64) = payload.get("pcm16_b64").and_then(JsonValue::as_str) {
            let raw = decode_base64(pcm_b64)
                .map_err(|e| StateError::BadRequest(format!("Invalid pcm16_b64: {e}")))?;
            let pcm = pcm16_le_bytes_to_samples(&raw)
                .map_err(|e| StateError::BadRequest(format!("Invalid PCM16 sample buffer: {e}")))?;
            let emb = extract_voice_embedding(&pcm, sample_rate_hz);
            guard.enrollment_embeddings.push(emb);
            if guard.enrollment_embeddings.len() > 3 {
                guard.enrollment_embeddings.truncate(3);
            }
        }

        let sample = EnrollmentSample {
            index: guard.enrollment_samples.len() + 1,
            phrase,
            duration_ms,
            quality_score,
            timestamp: now_iso_utc(),
        };
        guard.enrollment_samples.push(sample);
        if guard.enrollment_samples.len() > 3 {
            guard.enrollment_samples.truncate(3);
        }
        if guard.enrollment_samples.len() >= 3 {
            guard.voice_id_enrolled = true;
            guard.voiceprint_updated_at = Some(now_iso_utc());
            guard.voiceprint_profile =
                VoiceprintProfile::from_embeddings(&guard.enrollment_embeddings);
            persist_owner_voiceprint_0600(&guard).map_err(|e| {
                StateError::BadRequest(format!("Failed to persist local voiceprint: {e}"))
            })?;
        }
        let wake = build_wake_json(&guard);
        broadcast_locked(
            &mut guard,
            "snapshot",
            JsonValue::object([("wake", wake.clone())]),
        );
        Ok(wake)
    }

    pub fn reset_wake_voiceprint(&self) -> JsonValue {
        let mut guard = self.inner.lock().expect("presence state lock poisoned");
        guard.wake_enabled = false;
        guard.voice_id_enrolled = false;
        guard.voiceprint_updated_at = None;
        guard.enrollment_samples.clear();
        guard.enrollment_embeddings.clear();
        guard.voiceprint_profile = None;
        guard.last_verification = None;
        let path = voiceprint_path(&guard.state_dir);
        let _ = fs::remove_file(path);
        let wake = build_wake_json(&guard);
        let flags = build_flags_json(&guard);
        broadcast_locked(
            &mut guard,
            "snapshot",
            JsonValue::object([("wake", wake.clone()), ("flags", flags)]),
        );
        wake
    }

    pub fn verify_wake_speaker(&self, payload: &JsonValue) -> JsonValue {
        let mut guard = self.inner.lock().expect("presence state lock poisoned");
        let phrase = payload
            .get("phraseHeard")
            .and_then(JsonValue::as_str)
            .unwrap_or(&guard.wake_phrase)
            .to_string();
        let threshold = guard.threshold;

        // If raw local PCM16 audio is supplied and an acoustic owner voiceprint is enrolled,
        // score it directly on-device using pure-Rust formant DSP (zero cloud audio).
        let (speaker_type, score, accepted, reason) = if let (Some(pcm_b64), Some(profile)) = (
            payload.get("pcm16_b64").and_then(JsonValue::as_str),
            guard.voiceprint_profile.as_ref(),
        ) {
            let sr = payload
                .get("sampleRateHz")
                .and_then(JsonValue::as_f64)
                .map(|n| n as u32)
                .unwrap_or(16_000);
            match decode_base64(pcm_b64).and_then(|raw| pcm16_le_bytes_to_samples(&raw)) {
                Ok(samples) => {
                    let probe = extract_voice_embedding(&samples, sr);
                    let decision = profile.verify(&probe, threshold);
                    (
                        decision.speaker_type,
                        decision.score,
                        decision.accepted,
                        decision.reason,
                    )
                }
                Err(_) => (
                    "unknown".to_string(),
                    0.0,
                    false,
                    "invalid_local_pcm16_audio".to_string(),
                ),
            }
        } else {
            let speaker_type = payload
                .get("speakerType")
                .and_then(JsonValue::as_str)
                .unwrap_or("unknown")
                .to_string();
            let score = payload
                .get("score")
                .and_then(JsonValue::as_f64)
                .unwrap_or(0.0);
            let accepted = guard.voice_id_enrolled && speaker_type == "owner" && score >= threshold;
            let reason = if !guard.voice_id_enrolled {
                "voiceprint_not_enrolled"
            } else if speaker_type == "media" {
                "media_playback_rejected"
            } else if speaker_type != "owner" {
                "non_owner_voice_rejected"
            } else if score < threshold {
                "similarity_below_threshold"
            } else {
                "owner_verified"
            };
            (speaker_type, score, accepted, reason.to_string())
        };

        let rec = VerificationRecord {
            timestamp: now_iso_utc(),
            speaker_type,
            score,
            threshold,
            phrase_heard: phrase,
            accepted,
            reason,
        };
        let json = build_verification_json(&rec);
        guard.last_verification = Some(rec.clone());
        if !accepted {
            guard.rejection_log.insert(0, rec);
            guard.rejection_log.truncate(20);
        }
        let event_name = if accepted {
            "wake.detected"
        } else {
            "wake.rejected"
        };
        broadcast_locked(&mut guard, event_name, json.clone());
        json
    }

    pub fn update_pilot_config(&self, payload: &JsonValue) -> JsonValue {
        let mut guard = self.inner.lock().expect("presence state lock poisoned");
        if let Some(enabled) = payload.get("enabled").and_then(JsonValue::as_bool) {
            guard.pilot_enabled = enabled && !guard.emergency_stop_active;
        }
        if let Some(dry_run) = payload.get("dryRunMode").and_then(JsonValue::as_bool) {
            guard.dry_run_mode = dry_run;
        }
        if let Some(vision) = payload
            .get("visionConsentEnabled")
            .and_then(JsonValue::as_bool)
        {
            guard.vision_consent_enabled = vision;
        }
        if let Some(list) = payload.get("appAllowlist").and_then(JsonValue::as_array) {
            let mut cleaned = Vec::new();
            for item in list {
                if let Some(s) = item.as_str() {
                    let val: String = s.trim().chars().take(64).collect();
                    if !val.is_empty() && !cleaned.contains(&val) {
                        cleaned.push(val);
                    }
                }
            }
            guard.app_allowlist = cleaned;
        }
        let pilot = build_pilot_json(&guard);
        let flags = build_flags_json(&guard);
        broadcast_locked(
            &mut guard,
            "snapshot",
            JsonValue::object([("pilot", pilot.clone()), ("flags", flags)]),
        );
        pilot
    }

    pub fn decide_pilot_plan(
        &self,
        payload: &JsonValue,
        approve: bool,
    ) -> Result<JsonValue, StateError> {
        let plan_id = payload
            .get("plan_id")
            .and_then(JsonValue::as_str)
            .unwrap_or("");
        let expected_hash = payload
            .get("payload_hash")
            .and_then(JsonValue::as_str)
            .unwrap_or("");

        let mut guard = self.inner.lock().expect("presence state lock poisoned");
        if guard.emergency_stop_active {
            return Err(StateError::Forbidden(
                "Emergency Stop is active".to_string(),
            ));
        }

        let Some(pos) = guard
            .pending_plans
            .iter()
            .position(|p| p.plan_id == plan_id)
        else {
            return Err(StateError::BadRequest("Plan not found".to_string()));
        };

        let (plan_app, plan_hash, plan_uses_vision, plan_preview_id) = {
            let p = &guard.pending_plans[pos];
            (
                p.app.clone(),
                p.payload_hash.clone(),
                p.uses_vision,
                p.preview_id.clone(),
            )
        };

        if approve {
            if !expected_hash.is_empty() && expected_hash != plan_hash {
                append_audit(
                    &mut guard,
                    "approval_hash_mismatch",
                    "rejected",
                    format!("Payload hash mismatch on {plan_id}"),
                );
                return Err(StateError::Forbidden(
                    "Action preview hash mismatch".to_string(),
                ));
            }
            if !guard.app_allowlist.contains(&plan_app) {
                append_audit(
                    &mut guard,
                    "allowlist_block",
                    "refused",
                    format!("App {plan_app} is not in the Pilot allowlist"),
                );
                return Err(StateError::Forbidden("App is not allowlisted".to_string()));
            }
            if plan_uses_vision && !guard.vision_consent_enabled {
                return Err(StateError::Forbidden(
                    "Vision consent is required".to_string(),
                ));
            }
            let status = if guard.dry_run_mode || !guard.companion_connected {
                "completed_dry_run"
            } else {
                "approved_dispatched"
            };
            guard.pending_plans[pos].status = status.to_string();
            append_audit(
                &mut guard,
                "plan_approved",
                status,
                format!("Plan {plan_id} ({plan_preview_id}) -> {status}"),
            );
        } else {
            guard.pending_plans[pos].status = "denied".to_string();
            append_audit(
                &mut guard,
                "plan_denied",
                "denied",
                format!("Owner denied plan {plan_id} ({plan_preview_id})"),
            );
        }

        let plan_json = build_plan_json(&guard.pending_plans[pos]);
        broadcast_locked(&mut guard, "pilot.plan_updated", plan_json.clone());
        Ok(plan_json)
    }

    pub fn set_pilot_emergency_stop(&self, payload: &JsonValue) -> JsonValue {
        let active = payload
            .get("active")
            .and_then(JsonValue::as_bool)
            .unwrap_or(true);
        let reason: String = payload
            .get("reason")
            .and_then(JsonValue::as_str)
            .unwrap_or("Owner emergency stop")
            .chars()
            .take(200)
            .collect();

        let mut guard = self.inner.lock().expect("presence state lock poisoned");
        guard.emergency_stop_active = active;
        if active {
            guard.pilot_enabled = false;
            for plan in &mut guard.pending_plans {
                if plan.status == "pending_approval" || plan.status == "running" {
                    plan.status = "aborted_emergency_stop".to_string();
                }
            }
            append_audit(&mut guard, "emergency_stop", "halted", reason.clone());
        } else {
            append_audit(
                &mut guard,
                "emergency_stop_cleared",
                "armed_off",
                "Emergency stop cleared; Pilot stays OFF until explicitly re-enabled.".to_string(),
            );
        }
        let pilot = build_pilot_json(&guard);
        broadcast_locked(
            &mut guard,
            "pilot.emergency_stop",
            JsonValue::object([
                ("active", JsonValue::from(active)),
                ("reason", JsonValue::from(reason)),
                ("pilot", pilot.clone()),
            ]),
        );
        pilot
    }

    pub fn update_cloud_config(&self, payload: &JsonValue) -> Result<JsonValue, StateError> {
        if contains_forbidden_secret_field(payload) {
            return Err(StateError::BadRequest(
                "Plaintext API keys are forbidden; store secrets only in Curie's vault."
                    .to_string(),
            ));
        }

        let mut guard = self.inner.lock().expect("presence state lock poisoned");
        if let Some(ks) = payload.get("kill_switch").and_then(JsonValue::as_bool) {
            guard.cloud_kill_switch = ks;
            if ks {
                guard.cloud_enabled = false;
            }
        }
        if let Some(enabled) = payload.get("enabled").and_then(JsonValue::as_bool) {
            guard.cloud_enabled = enabled && !guard.cloud_kill_switch;
        }
        if let Some(providers) = payload
            .get("selected_providers")
            .and_then(JsonValue::as_array)
        {
            let mut filtered = Vec::new();
            for item in providers {
                if let Some(p) = item.as_str() {
                    if matches!(p, "nvidia_nim" | "openrouter")
                        && !filtered.iter().any(|existing: &String| existing == p)
                    {
                        filtered.push(p.to_string());
                    }
                }
            }
            guard.selected_providers = filtered;
        }
        if let Some(rl) = payload.get("rate_limited").and_then(JsonValue::as_bool) {
            guard.rate_limited = rl;
            if rl {
                guard.rate_limit_fallbacks += 1;
                guard.disclosure_route = "local_fallback".to_string();
                guard.disclosure_provider = "Curie Local Runtime".to_string();
                guard.disclosure_model = "local GGUF".to_string();
                guard.disclosure_at = now_iso_utc();
                guard.disclosure_fallback =
                    Some("Free cloud provider rate-limited; fell back to local model.".to_string());
            }
        }
        if !guard.cloud_enabled || guard.cloud_kill_switch {
            guard.disclosure_route = "local".to_string();
            guard.disclosure_provider = "Curie Local Runtime".to_string();
            guard.disclosure_model = "local GGUF".to_string();
            guard.disclosure_at = now_iso_utc();
            guard.disclosure_fallback = if guard.cloud_kill_switch {
                Some("Cloud Fast Lane kill switch engaged.".to_string())
            } else {
                None
            };
        }
        let cloud = build_cloud_json(&guard);
        broadcast_locked(&mut guard, "cloud.disclosure", cloud.clone());
        Ok(cloud)
    }
}

fn voiceprint_path(state_dir: &Path) -> PathBuf {
    state_dir.join("voiceprints").join("owner.vp.json")
}

fn persist_owner_voiceprint_0600(state: &InnerState) -> std::io::Result<()> {
    let vp_path = voiceprint_path(&state.state_dir);
    if let Some(parent) = vp_path.parent() {
        fs::create_dir_all(parent)?;
        #[cfg(unix)]
        fs::set_permissions(parent, fs::Permissions::from_mode(0o700))?;
    }
    let centroid_json = match &state.voiceprint_profile {
        Some(profile) => JsonValue::Array(
            profile
                .centroid
                .iter()
                .map(|&v| JsonValue::from((v * 100_000.0).round() / 100_000.0))
                .collect(),
        ),
        None => JsonValue::Null,
    };
    let payload = JsonValue::object([
        ("schema_version", JsonValue::from(2i64)),
        ("owner", JsonValue::from(state.owner_label.as_str())),
        ("wake_phrase", JsonValue::from(state.wake_phrase.as_str())),
        (
            "sample_count",
            JsonValue::from(state.enrollment_samples.len()),
        ),
        ("embedding_centroid", centroid_json),
        (
            "cloud_audio_policy",
            JsonValue::from("forbidden_local_only"),
        ),
        ("enrolled_at", JsonValue::from(now_iso_utc())),
    ])
    .to_json_string();

    let tmp_path = vp_path.with_extension("tmp");
    let mut opts = OpenOptions::new();
    opts.write(true).create(true).truncate(true);
    #[cfg(unix)]
    opts.mode(0o600);
    let mut file = opts.open(&tmp_path)?;
    file.write_all(payload.as_bytes())?;
    file.sync_all()?;
    drop(file);
    #[cfg(unix)]
    fs::set_permissions(&tmp_path, fs::Permissions::from_mode(0o600))?;
    fs::rename(&tmp_path, &vp_path)?;
    #[cfg(unix)]
    fs::set_permissions(&vp_path, fs::Permissions::from_mode(0o600))?;
    Ok(())
}

fn append_audit(state: &mut InnerState, event: &str, outcome: &str, detail: String) {
    state.audit_seq += 1;
    let entry = AuditEntry {
        id: format!("aud-{}", state.audit_seq),
        timestamp: now_iso_utc(),
        event: event.to_string(),
        outcome: outcome.to_string(),
        detail,
    };
    state.audit_log.insert(0, entry);
    state.audit_log.truncate(50);
}

fn broadcast_locked(state: &mut InnerState, event_type: &str, data: JsonValue) {
    let ts = now_iso_utc();
    state.last_event_at = ts.clone();
    let frame = JsonValue::object([
        ("type", JsonValue::from(event_type)),
        ("timestamp", JsonValue::from(ts)),
        ("data", data),
    ])
    .to_json_string();
    state
        .subscribers
        .retain(|tx| tx.try_send(frame.clone()).is_ok());
}

fn build_flags_json(s: &InnerState) -> JsonValue {
    JsonValue::object([
        ("wake_listening", JsonValue::from(s.wake_enabled)),
        ("pilot_enabled", JsonValue::from(s.pilot_enabled)),
        ("cloud_fast_lane", JsonValue::from(s.cloud_enabled)),
    ])
}

fn build_presence_json(s: &InnerState) -> JsonValue {
    JsonValue::object([
        ("state", JsonValue::from(s.presence_state.as_str())),
        ("previousState", JsonValue::from(s.previous_state.as_str())),
        ("statusText", JsonValue::from(s.status_text.as_str())),
        ("activeTool", JsonValue::from(s.active_tool.clone())),
        ("errorDetail", JsonValue::from(s.error_detail.clone())),
        ("reducedMotion", JsonValue::from(s.reduced_motion)),
        ("alwaysOnTopPinned", JsonValue::from(true)),
        ("compactMode", JsonValue::from(false)),
    ])
}

fn build_verification_json(rec: &VerificationRecord) -> JsonValue {
    JsonValue::object([
        ("timestamp", JsonValue::from(rec.timestamp.as_str())),
        ("speakerType", JsonValue::from(rec.speaker_type.as_str())),
        ("score", JsonValue::from(rec.score)),
        ("threshold", JsonValue::from(rec.threshold)),
        ("phraseHeard", JsonValue::from(rec.phrase_heard.as_str())),
        ("accepted", JsonValue::from(rec.accepted)),
        ("reason", JsonValue::from(rec.reason.as_str())),
        ("cloudAudioSent", JsonValue::from(false)),
    ])
}

fn build_wake_json(s: &InnerState) -> JsonValue {
    let samples = s
        .enrollment_samples
        .iter()
        .map(|smp| {
            JsonValue::object([
                ("index", JsonValue::from(smp.index)),
                ("phrase", JsonValue::from(smp.phrase.as_str())),
                ("durationMs", JsonValue::from(smp.duration_ms)),
                ("qualityScore", JsonValue::from(smp.quality_score)),
                ("capturedLocally", JsonValue::from(true)),
                ("timestamp", JsonValue::from(smp.timestamp.as_str())),
            ])
        })
        .collect();
    let rejections = s
        .rejection_log
        .iter()
        .map(build_verification_json)
        .collect();

    JsonValue::object([
        ("enabled", JsonValue::from(s.wake_enabled)),
        ("wakePhrase", JsonValue::from(s.wake_phrase.as_str())),
        ("pushToTalkActive", JsonValue::from(s.push_to_talk_active)),
        ("listeningVisible", JsonValue::from(s.listening_visible)),
        ("cloudAudioPolicy", JsonValue::from("forbidden_local_only")),
        ("voiceIdEnrolled", JsonValue::from(s.voice_id_enrolled)),
        ("ownerLabel", JsonValue::from(s.owner_label.as_str())),
        (
            "voiceprintPath",
            JsonValue::from(voiceprint_path(&s.state_dir).display().to_string()),
        ),
        (
            "voiceprintUpdatedAt",
            JsonValue::from(s.voiceprint_updated_at.clone()),
        ),
        (
            "enrollmentStep",
            JsonValue::from(s.enrollment_samples.len()),
        ),
        ("enrollmentSamples", JsonValue::Array(samples)),
        ("threshold", JsonValue::from(s.threshold)),
        (
            "lastVerification",
            s.last_verification
                .as_ref()
                .map(build_verification_json)
                .unwrap_or(JsonValue::Null),
        ),
        ("rejectionLog", JsonValue::Array(rejections)),
    ])
}

fn build_plan_json(p: &PilotPlan) -> JsonValue {
    let steps = p
        .steps
        .iter()
        .map(|st| {
            JsonValue::object([
                ("index", JsonValue::from(st.index)),
                ("action", JsonValue::from(st.action.as_str())),
                ("target", JsonValue::from(st.target.as_str())),
                ("mutating", JsonValue::from(st.mutating)),
                ("detail", JsonValue::from(st.detail.as_str())),
            ])
        })
        .collect();
    JsonValue::object([
        ("plan_id", JsonValue::from(p.plan_id.as_str())),
        ("preview_id", JsonValue::from(p.preview_id.as_str())),
        ("payload_hash", JsonValue::from(p.payload_hash.as_str())),
        ("title", JsonValue::from(p.title.as_str())),
        ("app", JsonValue::from(p.app.as_str())),
        ("risk", JsonValue::from(p.risk.as_str())),
        ("requires_approval", JsonValue::from(p.requires_approval)),
        ("uses_vision", JsonValue::from(p.uses_vision)),
        ("dry_run", JsonValue::from(p.dry_run)),
        ("status", JsonValue::from(p.status.as_str())),
        ("created_at", JsonValue::from(p.created_at.as_str())),
        ("steps", JsonValue::Array(steps)),
    ])
}

fn build_pilot_json(s: &InnerState) -> JsonValue {
    let allowlist = s
        .app_allowlist
        .iter()
        .map(|a| JsonValue::from(a.as_str()))
        .collect();
    let plans = s.pending_plans.iter().map(build_plan_json).collect();
    let audits = s
        .audit_log
        .iter()
        .map(|a| {
            JsonValue::object([
                ("id", JsonValue::from(a.id.as_str())),
                ("timestamp", JsonValue::from(a.timestamp.as_str())),
                ("event", JsonValue::from(a.event.as_str())),
                ("outcome", JsonValue::from(a.outcome.as_str())),
                ("detail", JsonValue::from(a.detail.as_str())),
            ])
        })
        .collect();

    JsonValue::object([
        ("enabled", JsonValue::from(s.pilot_enabled)),
        ("companionConnected", JsonValue::from(s.companion_connected)),
        ("companionHost", JsonValue::from(s.companion_host.as_str())),
        (
            "channelTransport",
            JsonValue::from("authenticated_local_or_tailscale"),
        ),
        (
            "ubuntuDirectControl",
            JsonValue::from(s.ubuntu_direct_control),
        ),
        (
            "accessibilityGranted",
            JsonValue::from(s.accessibility_granted),
        ),
        (
            "visionConsentEnabled",
            JsonValue::from(s.vision_consent_enabled),
        ),
        ("dryRunMode", JsonValue::from(s.dry_run_mode)),
        (
            "emergencyStopActive",
            JsonValue::from(s.emergency_stop_active),
        ),
        ("appAllowlist", JsonValue::Array(allowlist)),
        ("pendingPlans", JsonValue::Array(plans)),
        ("auditLog", JsonValue::Array(audits)),
    ])
}

fn build_cloud_json(s: &InnerState) -> JsonValue {
    let providers = s
        .selected_providers
        .iter()
        .map(|p| JsonValue::from(p.as_str()))
        .collect();
    JsonValue::object([
        ("enabled", JsonValue::from(s.cloud_enabled)),
        ("kill_switch", JsonValue::from(s.cloud_kill_switch)),
        ("selected_providers", JsonValue::Array(providers)),
        ("rate_limited", JsonValue::from(s.rate_limited)),
        (
            "activeDisclosure",
            JsonValue::object([
                ("route", JsonValue::from(s.disclosure_route.as_str())),
                ("provider", JsonValue::from(s.disclosure_provider.as_str())),
                ("model", JsonValue::from(s.disclosure_model.as_str())),
                ("disclosedAt", JsonValue::from(s.disclosure_at.as_str())),
                (
                    "fallbackReason",
                    JsonValue::from(s.disclosure_fallback.clone()),
                ),
            ]),
        ),
        (
            "vaultStatus",
            JsonValue::object([
                ("backend", JsonValue::from("curie_vault")),
                ("plaintextFilesForbidden", JsonValue::from(true)),
                (
                    "keysConfigured",
                    JsonValue::object([
                        ("nvidia_nim", JsonValue::from(false)),
                        ("openrouter", JsonValue::from(false)),
                    ]),
                ),
            ]),
        ),
        (
            "metrics",
            JsonValue::object([
                ("localAvgMs", JsonValue::from(s.local_avg_ms)),
                ("localP95Ms", JsonValue::from(s.local_p95_ms)),
                ("cloudAvgMs", JsonValue::from(s.cloud_avg_ms)),
                ("cloudP95Ms", JsonValue::from(s.cloud_p95_ms)),
                ("cloudTurns", JsonValue::from(s.cloud_turns)),
                ("localTurns", JsonValue::from(s.local_turns)),
                (
                    "rateLimitFallbacks",
                    JsonValue::from(s.rate_limit_fallbacks),
                ),
                ("privacyBlocks", JsonValue::from(s.privacy_blocks)),
            ]),
        ),
    ])
}

fn build_snapshot(s: &InnerState) -> JsonValue {
    JsonValue::object([
        ("runtime", JsonValue::from("rust-curie-presence")),
        ("adapterMode", JsonValue::from(s.adapter_mode.as_str())),
        ("backendUrl", JsonValue::from(s.backend_url.clone())),
        ("connected", JsonValue::from(true)),
        ("lastEventAt", JsonValue::from(s.last_event_at.as_str())),
        ("presence", build_presence_json(s)),
        ("flags", build_flags_json(s)),
        ("wake", build_wake_json(s)),
        ("pilot", build_pilot_json(s)),
        ("cloud", build_cloud_json(s)),
    ])
}
