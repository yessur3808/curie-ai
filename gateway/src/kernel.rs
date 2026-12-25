//! Phase 3B Native Rust Turn Kernel:
//!   1. Deterministic Intent & Risk Recognizer (zero LLM cost for clear intents)
//!   2. Per-Owner Isolated Session Memory Ring (secret-redacted, atomic clear)
//!   3. Vault Environment Destination Guard (parity with `services/vault_runtime.py`)

use std::collections::{HashMap, VecDeque};
use std::sync::{Arc, Mutex};

use curie_presence::json::JsonValue;
use curie_presence::state::now_iso_utc;

const FORBIDDEN_VAULT_ENV_KEYS: &[&str] = &[
    "PATH",
    "HOME",
    "PYTHONPATH",
    "PYTHONHOME",
    "PYTHONUSERBASE",
    "PYTHONSTARTUP",
    "LD_PRELOAD",
    "BASH_ENV",
    "ENV",
    "NODE_OPTIONS",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "GIT_SSH_COMMAND",
];

/// Exact parity with `services/vault_runtime.py::_validate_env_destination`.
pub fn validate_vault_env_destination(destination: &str) -> Result<(), String> {
    let bytes = destination.as_bytes();
    let valid_ident = !bytes.is_empty()
        && bytes[0].is_ascii_uppercase()
        && bytes
            .iter()
            .all(|b| b.is_ascii_uppercase() || b.is_ascii_digit() || *b == b'_');
    if !valid_ident
        || FORBIDDEN_VAULT_ENV_KEYS.contains(&destination)
        || destination.starts_with("LD_")
        || destination.starts_with("DYLD_")
    {
        return Err(format!("forbidden_env:{destination}"));
    }
    Ok(())
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TurnClassification {
    pub intent: &'static str,
    pub risk: &'static str,
    pub requires_preview: bool,
    pub dashboard_allowed: bool,
    pub private_domains: Vec<&'static str>,
}

impl TurnClassification {
    pub fn to_json(&self) -> JsonValue {
        JsonValue::object([
            ("intent", JsonValue::from(self.intent)),
            ("risk", JsonValue::from(self.risk)),
            ("requires_preview", JsonValue::from(self.requires_preview)),
            ("dashboard_allowed", JsonValue::from(self.dashboard_allowed)),
            (
                "private_domains",
                JsonValue::Array(
                    self.private_domains
                        .iter()
                        .map(|d| JsonValue::from(*d))
                        .collect(),
                ),
            ),
        ])
    }
}

fn has_any(lower: &str, needles: &[&str]) -> bool {
    needles.iter().any(|n| lower.contains(n))
}

/// Deterministic zero-latency turn classifier matching Curie's action boundary & risk model.
pub fn classify_turn(text: &str) -> TurnClassification {
    let lower = text.trim().to_ascii_lowercase();

    if has_any(&lower, &["emergency stop", "halt pilot", "abort all"]) {
        return TurnClassification {
            intent: "emergency_stop",
            risk: "none",
            requires_preview: false,
            dashboard_allowed: true,
            private_domains: vec![],
        };
    }

    if has_any(
        &lower,
        &["send email", "send an email", "email to ", "reply to email"],
    ) {
        return TurnClassification {
            intent: "gmail_send",
            risk: "mutating",
            requires_preview: true,
            dashboard_allowed: false,
            private_domains: vec!["email"],
        };
    }

    if has_any(
        &lower,
        &[
            "delete ",
            "remove ",
            "buy ",
            "purchase ",
            "install ",
            "uninstall ",
        ],
    ) && has_any(
        &lower,
        &["file", "reminder", "app", "package", "order", "event"],
    ) {
        return TurnClassification {
            intent: "mutating_action",
            risk: "high_risk_mutating",
            requires_preview: true,
            dashboard_allowed: false,
            private_domains: vec!["files"],
        };
    }

    if has_any(
        &lower,
        &[
            "turn on ",
            "turn off ",
            "switch on ",
            "switch off ",
            "dim the ",
        ],
    ) && has_any(&lower, &["lamp", "light", "lights", "fan", "tv", "ac"])
    {
        return TurnClassification {
            intent: "home_control",
            risk: "mutating",
            requires_preview: true,
            dashboard_allowed: false,
            private_domains: vec![],
        };
    }

    if has_any(&lower, &["set a reminder", "remind me", "create reminder"]) {
        return TurnClassification {
            intent: "reminder_create",
            risk: "mutating",
            requires_preview: true,
            dashboard_allowed: false,
            private_domains: vec!["calendar"],
        };
    }

    if has_any(
        &lower,
        &["check my calendar", "my schedule", "upcoming meetings"],
    ) {
        return TurnClassification {
            intent: "calendar_list",
            risk: "read_only",
            requires_preview: false,
            dashboard_allowed: false,
            private_domains: vec!["calendar"],
        };
    }

    if has_any(&lower, &["check my email", "check gmail", "read my inbox"]) {
        return TurnClassification {
            intent: "gmail_read",
            risk: "read_only",
            requires_preview: false,
            dashboard_allowed: false,
            private_domains: vec!["email"],
        };
    }

    if has_any(
        &lower,
        &["open app", "click ", "type into", "pilot ", "focus notes"],
    ) {
        return TurnClassification {
            intent: "pilot_action",
            risk: "mutating",
            requires_preview: true,
            dashboard_allowed: false,
            private_domains: vec!["tool_evidence"],
        };
    }

    if has_any(&lower, &["list my reminders", "my reminders"]) {
        return TurnClassification {
            intent: "reminder_list",
            risk: "read_only",
            requires_preview: false,
            dashboard_allowed: false,
            private_domains: vec!["calendar"],
        };
    }

    let mut private_domains = Vec::new();
    if has_any(&lower, &["remember", "my memory", "my preferences"]) {
        private_domains.push("memory");
    }
    if has_any(&lower, &["password", "api key", "secret", "token", "vault"]) {
        private_domains.push("secrets");
    }

    TurnClassification {
        intent: "conversation",
        risk: "none",
        requires_preview: false,
        dashboard_allowed: true,
        private_domains,
    }
}

/// Redacts common secret tokens before writing turns into session memory.
pub fn redact_secrets_for_memory(input: &str) -> String {
    if input.contains("-----BEGIN ") && input.contains("PRIVATE KEY-----") {
        return "[REDACTED_PRIVATE_KEY]".to_string();
    }
    let mut out = Vec::new();
    for word in input.split_whitespace() {
        let lower = word.to_ascii_lowercase();
        let looks_secret = (lower.starts_with("sk-") && word.len() >= 18)
            || (lower.starts_with("ghp_") && word.len() >= 22)
            || (lower.starts_with("nvapi-") && word.len() >= 20)
            || (lower.starts_with("xoxb-") && word.len() >= 20);
        if looks_secret {
            out.push("[REDACTED_SECRET]");
        } else {
            out.push(word);
        }
    }
    out.join(" ")
}

#[derive(Debug, Clone)]
pub struct MemoryTurn {
    pub role: String,
    pub content: String,
    pub timestamp: String,
}

struct MemoryInner {
    max_turns_per_session: usize,
    max_sessions: usize,
    /// Keyed strictly by `(owner_id, session_id)` for hard owner isolation.
    sessions: HashMap<(String, String), VecDeque<MemoryTurn>>,
}

#[derive(Clone)]
pub struct SessionMemoryStore {
    inner: Arc<Mutex<MemoryInner>>,
}

impl SessionMemoryStore {
    pub fn new(max_turns_per_session: usize, max_sessions: usize) -> Self {
        Self {
            inner: Arc::new(Mutex::new(MemoryInner {
                max_turns_per_session: max_turns_per_session.max(4),
                max_sessions: max_sessions.max(16),
                sessions: HashMap::new(),
            })),
        }
    }

    pub fn append_turn(&self, owner_id: &str, session_id: &str, role: &str, content: &str) {
        let redacted = redact_secrets_for_memory(content);
        if redacted.trim().is_empty() {
            return;
        }
        let key = (owner_id.to_string(), session_id.to_string());
        let mut guard = self.inner.lock().expect("session memory lock poisoned");
        if !guard.sessions.contains_key(&key) && guard.sessions.len() >= guard.max_sessions {
            if let Some(evict) = guard.sessions.keys().next().cloned() {
                guard.sessions.remove(&evict);
            }
        }
        let max_turns = guard.max_turns_per_session;
        let ring = guard.sessions.entry(key).or_default();
        if ring.len() >= max_turns {
            ring.pop_front();
        }
        ring.push_back(MemoryTurn {
            role: role.to_string(),
            content: redacted,
            timestamp: now_iso_utc(),
        });
    }

    pub fn history(&self, owner_id: &str, session_id: &str) -> Vec<MemoryTurn> {
        let key = (owner_id.to_string(), session_id.to_string());
        let guard = self.inner.lock().expect("session memory lock poisoned");
        guard
            .sessions
            .get(&key)
            .map(|ring| ring.iter().cloned().collect())
            .unwrap_or_default()
    }

    pub fn clear_owner(&self, owner_id: &str) -> usize {
        let mut guard = self.inner.lock().expect("session memory lock poisoned");
        let before = guard.sessions.len();
        guard.sessions.retain(|(owner, _), _| owner != owner_id);
        before - guard.sessions.len()
    }

    pub fn owner_summary_json(&self, owner_id: &str) -> JsonValue {
        let guard = self.inner.lock().expect("session memory lock poisoned");
        let mut sessions = Vec::new();
        for ((owner, sid), ring) in &guard.sessions {
            if owner == owner_id {
                sessions.push(JsonValue::object([
                    ("session_id", JsonValue::from(sid.as_str())),
                    ("turn_count", JsonValue::from(ring.len())),
                ]));
            }
        }
        JsonValue::object([
            ("owner_id", JsonValue::from(owner_id)),
            ("sessions", JsonValue::Array(sessions)),
        ])
    }
}
