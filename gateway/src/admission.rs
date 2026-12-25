//! Native Rust API request admission, concurrency fencing, and idempotency replay.
//!
//! Mirrors the contract of `native/api_voice_runtime` and `connectors/api.py`:
//! - Strict `user_id`, `message`, and RFC-4122 UUID `idempotency_key` validation
//! - Cross-owner idempotency key rejection (HTTP 403)
//! - Duplicate in-progress key rejection (HTTP 409)
//! - Per-owner concurrency cap (HTTP 429)
//! - Global max in-flight cap (HTTP 503)
//! - Lease-token fencing and TTL-bounded idempotency response replay (HTTP 200)

use std::collections::HashMap;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use curie_presence::json::JsonValue;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ValidatedChatRequest {
    pub user_id: String,
    pub message: String,
    pub request_id: String,
    pub stream: bool,
    pub voice_response: bool,
    pub username: Option<String>,
}

pub fn is_valid_uuid(raw: &str) -> bool {
    let bytes = raw.as_bytes();
    if bytes.len() != 36 {
        return false;
    }
    for (idx, &b) in bytes.iter().enumerate() {
        if matches!(idx, 8 | 13 | 18 | 23) {
            if b != b'-' {
                return false;
            }
        } else if !b.is_ascii_hexdigit() {
            return false;
        }
    }
    true
}

pub fn validate_chat_request(
    payload: &JsonValue,
    generated_id: &str,
) -> Result<ValidatedChatRequest, String> {
    let user_id = payload
        .get("user_id")
        .and_then(JsonValue::as_str)
        .ok_or_else(|| "user_id is required".to_string())?;
    if user_id.is_empty()
        || user_id.len() > 256
        || user_id.trim() != user_id
        || user_id.chars().any(char::is_control)
    {
        return Err(
            "user_id must be 1..=256 chars with no leading/trailing whitespace".to_string(),
        );
    }

    let message = payload
        .get("message")
        .and_then(JsonValue::as_str)
        .ok_or_else(|| "message is required".to_string())?;
    if message.is_empty() || message.len() > 10_000 || message.trim() != message {
        return Err(
            "message must be 1..=10000 chars with no leading/trailing whitespace".to_string(),
        );
    }

    let request_id = match payload.get("idempotency_key") {
        None | Some(JsonValue::Null) => generated_id.to_string(),
        Some(JsonValue::String(key)) if key.is_empty() => generated_id.to_string(),
        Some(JsonValue::String(key)) => {
            if !is_valid_uuid(key) {
                return Err("idempotency_key must be a valid UUID format".to_string());
            }
            key.clone()
        }
        _ => return Err("idempotency_key must be a valid UUID string".to_string()),
    };

    let stream = payload
        .get("stream")
        .and_then(JsonValue::as_bool)
        .unwrap_or(false);
    let voice_response = payload
        .get("voice_response")
        .and_then(JsonValue::as_bool)
        .unwrap_or(false);
    let username = payload
        .get("username")
        .and_then(JsonValue::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToString::to_string);

    Ok(ValidatedChatRequest {
        user_id: user_id.to_string(),
        message: message.to_string(),
        request_id,
        stream,
        voice_response,
        username,
    })
}

#[derive(Debug, Clone)]
pub enum AdmissionOutcome {
    Admitted { lease_token: u64 },
    Replay { response: JsonValue },
    CrossOwnerForbidden,
    InProgress,
    OwnerBusy,
    Overloaded,
}

#[derive(Debug, Clone)]
struct ActiveLease {
    owner_id: String,
    lease_token: u64,
    expires_at: Instant,
}

#[derive(Debug, Clone)]
struct CompletedEntry {
    owner_id: String,
    response: JsonValue,
    expires_at: Instant,
}

#[derive(Debug)]
struct CoordinatorInner {
    max_inflight: usize,
    max_per_owner: usize,
    max_completed: usize,
    next_lease: u64,
    active: HashMap<String, ActiveLease>,
    completed: HashMap<String, CompletedEntry>,
    admitted_total: u64,
    replayed_total: u64,
    rejected_busy_total: u64,
    rejected_overloaded_total: u64,
    rejected_forbidden_total: u64,
}

#[derive(Clone)]
pub struct AdmissionCoordinator {
    inner: Arc<Mutex<CoordinatorInner>>,
}

impl AdmissionCoordinator {
    pub fn new(max_inflight: usize, max_per_owner: usize, max_completed: usize) -> Self {
        Self {
            inner: Arc::new(Mutex::new(CoordinatorInner {
                max_inflight: max_inflight.max(1),
                max_per_owner: max_per_owner.max(1),
                max_completed: max_completed.max(16),
                next_lease: 1,
                active: HashMap::new(),
                completed: HashMap::new(),
                admitted_total: 0,
                replayed_total: 0,
                rejected_busy_total: 0,
                rejected_overloaded_total: 0,
                rejected_forbidden_total: 0,
            })),
        }
    }

    pub fn begin(&self, request_id: &str, owner_id: &str, lease_ttl: Duration) -> AdmissionOutcome {
        let now = Instant::now();
        let mut guard = self.inner.lock().expect("admission lock poisoned");
        guard.active.retain(|_, lease| lease.expires_at > now);
        guard.completed.retain(|_, entry| entry.expires_at > now);

        if let Some(done) = guard.completed.get(request_id) {
            if done.owner_id != owner_id {
                guard.rejected_forbidden_total += 1;
                return AdmissionOutcome::CrossOwnerForbidden;
            }
            let response = done.response.clone();
            guard.replayed_total += 1;
            return AdmissionOutcome::Replay { response };
        }

        if let Some(active) = guard.active.get(request_id) {
            if active.owner_id != owner_id {
                guard.rejected_forbidden_total += 1;
                return AdmissionOutcome::CrossOwnerForbidden;
            }
            return AdmissionOutcome::InProgress;
        }

        if guard.active.len() >= guard.max_inflight {
            guard.rejected_overloaded_total += 1;
            return AdmissionOutcome::Overloaded;
        }

        let owner_active = guard
            .active
            .values()
            .filter(|l| l.owner_id == owner_id)
            .count();
        if owner_active >= guard.max_per_owner {
            guard.rejected_busy_total += 1;
            return AdmissionOutcome::OwnerBusy;
        }

        let lease_token = guard.next_lease;
        guard.next_lease += 1;
        guard.active.insert(
            request_id.to_string(),
            ActiveLease {
                owner_id: owner_id.to_string(),
                lease_token,
                expires_at: now + lease_ttl,
            },
        );
        guard.admitted_total += 1;
        AdmissionOutcome::Admitted { lease_token }
    }

    pub fn finish(
        &self,
        request_id: &str,
        lease_token: u64,
        response: JsonValue,
        replay_ttl: Duration,
    ) -> Result<(), &'static str> {
        let now = Instant::now();
        let mut guard = self.inner.lock().expect("admission lock poisoned");
        let Some(existing) = guard.active.get(request_id) else {
            return Err("lease_stale");
        };
        if existing.lease_token != lease_token {
            return Err("lease_stale");
        }
        let owner_id = existing.owner_id.clone();
        guard.active.remove(request_id);
        if guard.completed.len() >= guard.max_completed {
            if let Some(oldest_key) = guard
                .completed
                .iter()
                .min_by_key(|(_, v)| v.expires_at)
                .map(|(k, _)| k.clone())
            {
                guard.completed.remove(&oldest_key);
            }
        }
        guard.completed.insert(
            request_id.to_string(),
            CompletedEntry {
                owner_id,
                response,
                expires_at: now + replay_ttl,
            },
        );
        Ok(())
    }

    pub fn fail(&self, request_id: &str, lease_token: u64) {
        let mut guard = self.inner.lock().expect("admission lock poisoned");
        if guard
            .active
            .get(request_id)
            .is_some_and(|l| l.lease_token == lease_token)
        {
            guard.active.remove(request_id);
        }
    }

    pub fn snapshot_json(&self) -> JsonValue {
        let now = Instant::now();
        let mut guard = self.inner.lock().expect("admission lock poisoned");
        guard.active.retain(|_, lease| lease.expires_at > now);
        guard.completed.retain(|_, entry| entry.expires_at > now);
        JsonValue::object([
            ("active_inflight", JsonValue::from(guard.active.len())),
            ("max_inflight", JsonValue::from(guard.max_inflight)),
            ("max_per_owner", JsonValue::from(guard.max_per_owner)),
            ("cached_replays", JsonValue::from(guard.completed.len())),
            (
                "admitted_total",
                JsonValue::from(guard.admitted_total as i64),
            ),
            (
                "replayed_total",
                JsonValue::from(guard.replayed_total as i64),
            ),
            (
                "rejected_busy_total",
                JsonValue::from(guard.rejected_busy_total as i64),
            ),
            (
                "rejected_overloaded_total",
                JsonValue::from(guard.rejected_overloaded_total as i64),
            ),
            (
                "rejected_forbidden_total",
                JsonValue::from(guard.rejected_forbidden_total as i64),
            ),
        ])
    }
}
