//! Phase 3A Native Rust Security Policy Engine:
//!   1. Deterministic Cloud Fast Lane Privacy Router (never sends memory, email,
//!      calendar, files, secrets, personal_data, or tool_evidence to cloud models).
//!   2. Immutable, Owner-Bound SHA-256 Action Preview Store matching
//!      `services/action_previews.py` invariants (owner scope hash, canonical payload
//!      hash, TTL expiry, tamper detection, single-use consumption).

use std::collections::{BTreeSet, HashMap};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use curie_presence::json::JsonValue;
use curie_presence::state::now_iso_utc;

use crate::crypto::sha256_hex;

pub const PRIVATE_DOMAINS: &[&str] = &[
    "memory",
    "email",
    "calendar",
    "files",
    "secrets",
    "personal_data",
    "tool_evidence",
];

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PrivacyRouteDecision {
    pub route: &'static str,
    pub eligible: bool,
    pub provider: String,
    pub model: String,
    pub blocked_domains: Vec<String>,
    pub reason: String,
}

impl PrivacyRouteDecision {
    pub fn to_json(&self) -> JsonValue {
        JsonValue::object([
            ("route", JsonValue::from(self.route)),
            ("eligible", JsonValue::from(self.eligible)),
            ("provider", JsonValue::from(self.provider.as_str())),
            ("model", JsonValue::from(self.model.as_str())),
            (
                "blocked_domains",
                JsonValue::Array(
                    self.blocked_domains
                        .iter()
                        .map(|d| JsonValue::from(d.as_str()))
                        .collect(),
                ),
            ),
            ("reason", JsonValue::from(self.reason.as_str())),
        ])
    }
}

fn contains_word_ci(lower: &str, needle: &str) -> bool {
    let bytes = lower.as_bytes();
    let nbytes = needle.as_bytes();
    if nbytes.is_empty() || nbytes.len() > bytes.len() {
        return false;
    }
    let mut pos = 0;
    while let Some(idx) = lower[pos..].find(needle) {
        let start = pos + idx;
        let end = start + nbytes.len();
        let left = start == 0 || !bytes[start - 1].is_ascii_alphanumeric();
        let right = end == bytes.len() || !bytes[end].is_ascii_alphanumeric();
        if left && right {
            return true;
        }
        pos = start + 1;
    }
    false
}

/// Deterministic Privacy Router for Curie's optional free Cloud Fast Lane.
pub fn evaluate_privacy_route(
    prompt: &str,
    context_flags: &JsonValue,
    cloud_snapshot: &JsonValue,
) -> PrivacyRouteDecision {
    let kill_switch = cloud_snapshot
        .get("kill_switch")
        .and_then(JsonValue::as_bool)
        .unwrap_or(false);
    if kill_switch {
        return PrivacyRouteDecision {
            route: "local",
            eligible: false,
            provider: "Curie Local Runtime".to_string(),
            model: "local GGUF".to_string(),
            blocked_domains: vec!["kill_switch".to_string()],
            reason: "Cloud Fast Lane kill switch is active — routed to local model.".to_string(),
        };
    }

    let enabled = cloud_snapshot
        .get("enabled")
        .and_then(JsonValue::as_bool)
        .unwrap_or(false);
    if !enabled {
        return PrivacyRouteDecision {
            route: "local",
            eligible: false,
            provider: "Curie Local Runtime".to_string(),
            model: "local GGUF".to_string(),
            blocked_domains: vec!["feature_disabled".to_string()],
            reason: "Cloud Fast Lane is disabled by default — routed to local model.".to_string(),
        };
    }

    let mut blocked = BTreeSet::new();
    for &domain in PRIVATE_DOMAINS {
        if context_flags
            .get(domain)
            .and_then(JsonValue::as_bool)
            .unwrap_or(false)
        {
            blocked.insert(domain.to_string());
        }
    }

    let lower = prompt.to_ascii_lowercase();
    let keyword_rules: &[(&str, &[&str])] = &[
        (
            "memory",
            &[
                "remember",
                "my memory",
                "what do you know about me",
                "my preferences",
            ],
        ),
        ("email", &["email", "gmail", "inbox", "draft to"]),
        (
            "calendar",
            &["calendar", "meeting", "schedule", "appointment", "agenda"],
        ),
        (
            "files",
            &["file", "folder", "desktop", "documents", "repo", "codebase"],
        ),
        (
            "secrets",
            &[
                "password",
                "token",
                "api key",
                "apikey",
                "secret",
                "vault",
                "credential",
                "ssh key",
            ],
        ),
        (
            "personal_data",
            &[
                "ssn",
                "passport",
                "bank",
                "schwab",
                "portfolio",
                "address",
                "phone number",
                "credit card",
                "medical",
            ],
        ),
        (
            "tool_evidence",
            &[
                "tool output",
                "screenshot",
                "pilot",
                "accessibility tree",
                "terminal log",
            ],
        ),
    ];

    for (domain, keywords) in keyword_rules {
        if keywords.iter().any(|kw| contains_word_ci(&lower, kw)) {
            blocked.insert((*domain).to_string());
        }
    }

    if !blocked.is_empty() {
        let list: Vec<String> = blocked.into_iter().collect();
        return PrivacyRouteDecision {
            route: "local",
            eligible: false,
            provider: "Curie Local Runtime".to_string(),
            model: "local GGUF".to_string(),
            reason: format!(
                "Privacy router kept turn local ({} never leave this host).",
                list.join(", ")
            ),
            blocked_domains: list,
        };
    }

    let selected: Vec<&str> = cloud_snapshot
        .get("selected_providers")
        .and_then(JsonValue::as_array)
        .map(|arr| arr.iter().filter_map(JsonValue::as_str).collect())
        .unwrap_or_default();

    let chosen = selected.into_iter().find_map(|p| match p {
        "nvidia_nim" => Some((
            "NVIDIA Nemotron (Free)",
            "nvidia/llama-3.3-nemotron-super-49b-v1:free",
        )),
        "openrouter" => Some(("OpenRouter Free Models", "openrouter/free")),
        _ => None,
    });

    let Some((provider_label, model_id)) = chosen else {
        return PrivacyRouteDecision {
            route: "local",
            eligible: false,
            provider: "Curie Local Runtime".to_string(),
            model: "local GGUF".to_string(),
            blocked_domains: vec!["no_provider_opted_in".to_string()],
            reason: "No free cloud provider opted in — routed to local model.".to_string(),
        };
    };

    let rate_limited = cloud_snapshot
        .get("rate_limited")
        .and_then(JsonValue::as_bool)
        .unwrap_or(false);
    if rate_limited {
        return PrivacyRouteDecision {
            route: "local_fallback",
            eligible: false,
            provider: "Curie Local Runtime".to_string(),
            model: "local GGUF".to_string(),
            blocked_domains: vec!["rate_limited".to_string()],
            reason: format!(
                "{provider_label} rate-limited — fell back to local model automatically."
            ),
        };
    }

    PrivacyRouteDecision {
        route: "cloud_fast_lane",
        eligible: true,
        provider: provider_label.to_string(),
        model: model_id.to_string(),
        blocked_domains: Vec::new(),
        reason: format!("Non-private casual turn eligible for {provider_label}."),
    }
}

#[derive(Debug, Clone)]
pub struct ActionPreviewRecord {
    pub id: String,
    pub owner_scope_hash: String,
    pub action: String,
    pub summary: String,
    pub payload_hash: String,
    pub created_at: String,
    pub expires_at: Instant,
    pub consumed: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PreviewError {
    NotFound,
    OwnerMismatch,
    ActionMismatch,
    HashMismatch,
    Expired,
    AlreadyConsumed,
}

impl PreviewError {
    pub fn status_code(&self) -> u16 {
        match self {
            Self::NotFound => 404,
            Self::OwnerMismatch | Self::ActionMismatch | Self::HashMismatch => 403,
            Self::Expired | Self::AlreadyConsumed => 409,
        }
    }

    pub fn message(&self) -> &'static str {
        match self {
            Self::NotFound => "That action preview no longer exists",
            Self::OwnerMismatch => "That action preview belongs to another owner",
            Self::ActionMismatch => "The approved action does not match its preview",
            Self::HashMismatch => "The action preview changed after it was created",
            Self::Expired => "That action preview has expired; please generate a new one",
            Self::AlreadyConsumed => "That action preview has already been used",
        }
    }
}

#[derive(Clone)]
pub struct ActionPreviewStore {
    inner: Arc<Mutex<PreviewInner>>,
}

struct PreviewInner {
    seq: u64,
    items: HashMap<String, ActionPreviewRecord>,
}

impl Default for ActionPreviewStore {
    fn default() -> Self {
        Self::new()
    }
}

impl ActionPreviewStore {
    pub fn new() -> Self {
        Self {
            inner: Arc::new(Mutex::new(PreviewInner {
                seq: 1,
                items: HashMap::new(),
            })),
        }
    }

    fn owner_hash(owner_id: &str) -> String {
        sha256_hex(owner_id.as_bytes())[..24].to_string()
    }

    pub fn create(
        &self,
        owner_id: &str,
        action: &str,
        summary: &str,
        payload: &JsonValue,
        ttl: Duration,
    ) -> ActionPreviewRecord {
        let now = Instant::now();
        let canonical = payload.to_json_string();
        let payload_hash = sha256_hex(canonical.as_bytes());
        let owner_scope_hash = Self::owner_hash(owner_id);

        let mut guard = self.inner.lock().expect("preview store lock poisoned");
        guard.items.retain(|_, rec| rec.expires_at > now);
        let seq = guard.seq;
        guard.seq += 1;

        let id_seed = format!("{owner_scope_hash}:{action}:{seq}:{payload_hash}");
        let id = sha256_hex(id_seed.as_bytes())[..16].to_string();
        let rec = ActionPreviewRecord {
            id: id.clone(),
            owner_scope_hash,
            action: action.to_string(),
            summary: summary.chars().take(1000).collect(),
            payload_hash,
            created_at: now_iso_utc(),
            expires_at: now + ttl,
            consumed: false,
        };
        guard.items.insert(id, rec.clone());
        rec
    }

    pub fn consume(
        &self,
        owner_id: &str,
        preview_id: &str,
        expected_hash: &str,
        expected_action: Option<&str>,
    ) -> Result<ActionPreviewRecord, PreviewError> {
        let now = Instant::now();
        let expected_owner = Self::owner_hash(owner_id);
        let mut guard = self.inner.lock().expect("preview store lock poisoned");
        let rec = guard
            .items
            .get_mut(preview_id)
            .ok_or(PreviewError::NotFound)?;

        if rec.owner_scope_hash != expected_owner {
            return Err(PreviewError::OwnerMismatch);
        }
        if let Some(act) = expected_action {
            if !act.is_empty() && rec.action != act {
                return Err(PreviewError::ActionMismatch);
            }
        }
        if rec.payload_hash != expected_hash {
            return Err(PreviewError::HashMismatch);
        }
        if rec.expires_at <= now {
            return Err(PreviewError::Expired);
        }
        if rec.consumed {
            return Err(PreviewError::AlreadyConsumed);
        }
        rec.consumed = true;
        Ok(rec.clone())
    }
}
