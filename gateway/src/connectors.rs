//! Phase 2 Native Rust Connector Ingress, Webhook Signature Verification,
//! Deduplication, and Per-Conversation Delivery Queue.
//!
//! Replaces Python webhook verification and queueing hot paths with zero-allocation
//! constant-time HMAC-SHA256 verification and deterministic bounded FIFO queues.

use std::collections::{HashMap, VecDeque};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use curie_presence::json::JsonValue;
use curie_presence::state::now_iso_utc;

use crate::auth::constant_time_eq;
use crate::crypto::{base64_encode, hmac_sha256, hmac_sha256_hex};

/// Verifies Slack v0 webhook signature with a 5-minute replay window.
pub fn verify_slack_signature(
    signing_secret: &str,
    timestamp_header: &str,
    signature_header: &str,
    raw_body: &[u8],
    now_unix_secs: i64,
) -> bool {
    let Ok(ts) = timestamp_header.trim().parse::<i64>() else {
        return false;
    };
    if (now_unix_secs - ts).abs() > 300 {
        return false;
    }
    let mut base = Vec::with_capacity(timestamp_header.len() + raw_body.len() + 4);
    base.extend_from_slice(b"v0:");
    base.extend_from_slice(timestamp_header.trim().as_bytes());
    base.push(b':');
    base.extend_from_slice(raw_body);
    let expected = format!("v0={}", hmac_sha256_hex(signing_secret.as_bytes(), &base));
    constant_time_eq(&expected, signature_header.trim())
}

/// Verifies LINE webhook `X-Line-Signature` (`Base64(HMAC-SHA256(secret, body))`).
pub fn verify_line_signature(
    channel_secret: &str,
    signature_header: &str,
    raw_body: &[u8],
) -> bool {
    let digest = hmac_sha256(channel_secret.as_bytes(), raw_body);
    let expected = base64_encode(&digest);
    constant_time_eq(&expected, signature_header.trim())
}

/// Verifies Meta/WhatsApp `X-Hub-Signature-256` (`sha256=<hex>`).
pub fn verify_meta_signature(app_secret: &str, signature_header: &str, raw_body: &[u8]) -> bool {
    let expected = format!(
        "sha256={}",
        hmac_sha256_hex(app_secret.as_bytes(), raw_body)
    );
    constant_time_eq(&expected, signature_header.trim())
}

/// Verifies Telegram `X-Telegram-Bot-Api-Secret-Token` header in constant time.
pub fn verify_telegram_secret(expected_secret: &str, provided_header: &str) -> bool {
    !expected_secret.is_empty() && constant_time_eq(expected_secret.trim(), provided_header.trim())
}

#[derive(Debug, Clone)]
pub struct InboundEnvelope {
    pub channel: String,
    pub conversation_id: String,
    pub message_id: String,
    pub user_id: String,
    pub text: String,
    pub received_at: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum IngestOutcome {
    Enqueued { queue_depth: usize },
    Duplicate,
    QueueFull,
}

struct QueueInner {
    max_total: usize,
    max_per_conversation: usize,
    dedup_ttl: Duration,
    queues: HashMap<String, VecDeque<InboundEnvelope>>,
    dedup: HashMap<String, Instant>,
    enqueued_total: u64,
    delivered_total: u64,
    duplicate_total: u64,
    rejected_full_total: u64,
    signature_failures_total: u64,
}

#[derive(Clone)]
pub struct ConnectorHub {
    inner: Arc<Mutex<QueueInner>>,
}

impl ConnectorHub {
    pub fn new(max_total: usize, max_per_conversation: usize, dedup_ttl: Duration) -> Self {
        Self {
            inner: Arc::new(Mutex::new(QueueInner {
                max_total: max_total.max(16),
                max_per_conversation: max_per_conversation.max(2),
                dedup_ttl,
                queues: HashMap::new(),
                dedup: HashMap::new(),
                enqueued_total: 0,
                delivered_total: 0,
                duplicate_total: 0,
                rejected_full_total: 0,
                signature_failures_total: 0,
            })),
        }
    }

    pub fn record_signature_failure(&self) {
        let mut guard = self.inner.lock().expect("connector hub lock poisoned");
        guard.signature_failures_total += 1;
    }

    pub fn ingest(&self, env: InboundEnvelope) -> IngestOutcome {
        let now = Instant::now();
        let dedup_key = format!("{}:{}", env.channel, env.message_id);
        let conv_key = format!("{}:{}", env.channel, env.conversation_id);

        let mut guard = self.inner.lock().expect("connector hub lock poisoned");
        guard.dedup.retain(|_, exp| *exp > now);

        if guard.dedup.contains_key(&dedup_key) {
            guard.duplicate_total += 1;
            return IngestOutcome::Duplicate;
        }

        let total_queued: usize = guard.queues.values().map(VecDeque::len).sum();
        if total_queued >= guard.max_total {
            guard.rejected_full_total += 1;
            return IngestOutcome::QueueFull;
        }

        let conv_len = guard.queues.get(&conv_key).map_or(0, VecDeque::len);
        if conv_len >= guard.max_per_conversation {
            guard.rejected_full_total += 1;
            return IngestOutcome::QueueFull;
        }

        let ttl = guard.dedup_ttl;
        guard.dedup.insert(dedup_key, now + ttl);
        let entry = guard.queues.entry(conv_key).or_default();
        entry.push_back(env);
        guard.enqueued_total += 1;
        IngestOutcome::Enqueued {
            queue_depth: total_queued + 1,
        }
    }

    pub fn pop_next(&self, channel: &str, conversation_id: &str) -> Option<InboundEnvelope> {
        let conv_key = format!("{channel}:{conversation_id}");
        let mut guard = self.inner.lock().expect("connector hub lock poisoned");
        let item = guard
            .queues
            .get_mut(&conv_key)
            .and_then(VecDeque::pop_front);
        if item.is_some() {
            guard.delivered_total += 1;
            if guard.queues.get(&conv_key).is_some_and(VecDeque::is_empty) {
                guard.queues.remove(&conv_key);
            }
        }
        item
    }

    pub fn status_json(&self) -> JsonValue {
        let now = Instant::now();
        let mut guard = self.inner.lock().expect("connector hub lock poisoned");
        guard.dedup.retain(|_, exp| *exp > now);
        let queued: usize = guard.queues.values().map(VecDeque::len).sum();
        let conversations = guard.queues.len();
        JsonValue::object([
            ("runtime", JsonValue::from("rust-connector-hub")),
            ("captured_at", JsonValue::from(now_iso_utc())),
            ("queued_messages", JsonValue::from(queued)),
            ("active_conversations", JsonValue::from(conversations)),
            ("dedup_cache_size", JsonValue::from(guard.dedup.len())),
            (
                "enqueued_total",
                JsonValue::from(guard.enqueued_total as i64),
            ),
            (
                "delivered_total",
                JsonValue::from(guard.delivered_total as i64),
            ),
            (
                "duplicate_total",
                JsonValue::from(guard.duplicate_total as i64),
            ),
            (
                "rejected_full_total",
                JsonValue::from(guard.rejected_full_total as i64),
            ),
            (
                "signature_failures_total",
                JsonValue::from(guard.signature_failures_total as i64),
            ),
        ])
    }
}

pub fn unix_now_secs() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}
