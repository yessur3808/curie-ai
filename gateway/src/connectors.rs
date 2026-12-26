//! Phase 2 Native Rust Connector Ingress, Webhook Signature Verification,
//! Deduplication, and Per-Conversation Delivery Queue.
//!
//! Replaces Python webhook verification and queueing hot paths with zero-allocation
//! constant-time HMAC-SHA256 verification and deterministic bounded FIFO queues.

use std::collections::{HashMap, VecDeque};
use std::io::{BufRead, BufReader, Write};
use std::net::TcpStream;
use std::process::{Command, Stdio};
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

#[derive(Debug, Clone)]
pub struct OutboundDelivery {
    pub delivery_id: String,
    pub channel: String,
    pub destination: String,
    pub text: String,
    pub attempts: u32,
    pub max_attempts: u32,
    pub next_attempt_at_unix: i64,
    pub last_error: Option<String>,
}

impl OutboundDelivery {
    pub fn to_json(&self) -> JsonValue {
        JsonValue::object([
            ("delivery_id", JsonValue::from(self.delivery_id.as_str())),
            ("channel", JsonValue::from(self.channel.as_str())),
            ("destination", JsonValue::from(self.destination.as_str())),
            ("text", JsonValue::from(self.text.as_str())),
            ("attempts", JsonValue::from(self.attempts as i64)),
            ("max_attempts", JsonValue::from(self.max_attempts as i64)),
            (
                "next_attempt_at_unix",
                JsonValue::from(self.next_attempt_at_unix),
            ),
            ("last_error", JsonValue::from(self.last_error.clone())),
        ])
    }
}

struct QueueInner {
    max_total: usize,
    max_per_conversation: usize,
    dedup_ttl: Duration,
    queues: HashMap<String, VecDeque<InboundEnvelope>>,
    dedup: HashMap<String, Instant>,
    outbound_seq: u64,
    outbound_pending: VecDeque<OutboundDelivery>,
    outbound_inflight: HashMap<String, OutboundDelivery>,
    outbound_dead_letter: VecDeque<OutboundDelivery>,
    outbound_delivered_total: u64,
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
                outbound_seq: 1,
                outbound_pending: VecDeque::new(),
                outbound_inflight: HashMap::new(),
                outbound_dead_letter: VecDeque::new(),
                outbound_delivered_total: 0,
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

    /// Phase 2B: Enqueue an outbound connector reply with deterministic exponential backoff.
    pub fn enqueue_outbound(
        &self,
        channel: &str,
        destination: &str,
        text: &str,
        max_attempts: u32,
        now_unix: i64,
    ) -> Result<OutboundDelivery, &'static str> {
        let mut guard = self.inner.lock().expect("connector hub lock poisoned");
        if guard.outbound_pending.len() >= guard.max_total {
            return Err("outbound_queue_full");
        }
        let id = format!("out-{:06}", guard.outbound_seq);
        guard.outbound_seq += 1;
        let job = OutboundDelivery {
            delivery_id: id,
            channel: channel.to_string(),
            destination: destination.to_string(),
            text: text.to_string(),
            attempts: 0,
            max_attempts: max_attempts.clamp(1, 10),
            next_attempt_at_unix: now_unix,
            last_error: None,
        };
        guard.outbound_pending.push_back(job.clone());
        Ok(job)
    }

    pub fn pop_due_outbound(&self, now_unix: i64) -> Option<OutboundDelivery> {
        let mut guard = self.inner.lock().expect("connector hub lock poisoned");
        let idx = guard
            .outbound_pending
            .iter()
            .position(|j| j.next_attempt_at_unix <= now_unix)?;
        let mut job = guard.outbound_pending.remove(idx)?;
        job.attempts += 1;
        guard
            .outbound_inflight
            .insert(job.delivery_id.clone(), job.clone());
        Some(job)
    }

    pub fn ack_outbound(&self, delivery_id: &str) -> bool {
        let mut guard = self.inner.lock().expect("connector hub lock poisoned");
        if guard.outbound_inflight.remove(delivery_id).is_some() {
            guard.outbound_delivered_total += 1;
            true
        } else {
            false
        }
    }

    /// Fails an in-flight outbound delivery: reschedules with exponential backoff (`2^attempt`s,
    /// capped at 300s) or moves to dead-letter queue once `attempts >= max_attempts`.
    pub fn fail_outbound(
        &self,
        delivery_id: &str,
        error: &str,
        now_unix: i64,
    ) -> Option<(&'static str, OutboundDelivery)> {
        let mut guard = self.inner.lock().expect("connector hub lock poisoned");
        let mut job = guard.outbound_inflight.remove(delivery_id)?;
        job.last_error = Some(error.chars().take(200).collect());
        if job.attempts >= job.max_attempts {
            guard.outbound_dead_letter.push_front(job.clone());
            guard.outbound_dead_letter.truncate(100);
            Some(("dead_letter", job))
        } else {
            let backoff_secs = (1i64 << job.attempts.min(8)).min(300);
            job.next_attempt_at_unix = now_unix + backoff_secs;
            guard.outbound_pending.push_back(job.clone());
            Some(("requeued_with_backoff", job))
        }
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
            (
                "outbound_pending",
                JsonValue::from(guard.outbound_pending.len()),
            ),
            (
                "outbound_inflight",
                JsonValue::from(guard.outbound_inflight.len()),
            ),
            (
                "outbound_delivered_total",
                JsonValue::from(guard.outbound_delivered_total as i64),
            ),
            (
                "outbound_dead_letter",
                JsonValue::from(guard.outbound_dead_letter.len()),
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

#[derive(Debug, Clone)]
pub struct OutboundDispatchResult {
    pub delivery_id: String,
    pub channel: String,
    pub outcome: String,
    pub http_status: Option<u16>,
    pub detail: String,
}

impl OutboundDispatchResult {
    pub fn to_json(&self) -> JsonValue {
        JsonValue::object([
            ("delivery_id", JsonValue::from(self.delivery_id.as_str())),
            ("channel", JsonValue::from(self.channel.as_str())),
            ("outcome", JsonValue::from(self.outcome.as_str())),
            (
                "http_status",
                JsonValue::from(self.http_status.map(i64::from)),
            ),
            ("detail", JsonValue::from(self.detail.as_str())),
        ])
    }
}

/// Validates platform outbound URLs: allows only loopback HTTP (for local testing)
/// or official Telegram / Slack / Discord HTTPS API hosts.
pub fn is_allowed_outbound_endpoint(channel: &str, url: &str) -> bool {
    let trimmed = url.trim();
    if trimmed.starts_with("http://127.0.0.1") || trimmed.starts_with("http://localhost") {
        return true;
    }
    match channel {
        "telegram" => trimmed.starts_with("https://api.telegram.org/"),
        "slack" => trimmed.starts_with("https://slack.com/api/"),
        "discord" => trimmed.starts_with("https://discord.com/api/"),
        _ => false,
    }
}

/// Builds the canonical platform JSON payload for Telegram, Slack, or Discord.
pub fn build_platform_outbound_body(job: &OutboundDelivery) -> JsonValue {
    match job.channel.as_str() {
        "telegram" => JsonValue::object([
            ("chat_id", JsonValue::from(job.destination.as_str())),
            ("text", JsonValue::from(job.text.as_str())),
        ]),
        "slack" => JsonValue::object([
            ("channel", JsonValue::from(job.destination.as_str())),
            ("text", JsonValue::from(job.text.as_str())),
        ]),
        "discord" => JsonValue::object([("content", JsonValue::from(job.text.as_str()))]),
        _ => JsonValue::object([
            ("destination", JsonValue::from(job.destination.as_str())),
            ("text", JsonValue::from(job.text.as_str())),
        ]),
    }
}

/// Phase 2C: Pops the next due outbound delivery and dispatches it to Telegram/Slack/Discord
/// (or a loopback test server), automatically acking on 2xx or applying exponential backoff /
/// dead-letter handling on 429/5xx/transport error.
pub fn dispatch_next_outbound(
    hub: &ConnectorHub,
    now_unix: i64,
    endpoint_url: &str,
    auth_token: Option<&str>,
) -> Option<OutboundDispatchResult> {
    let job = hub.pop_due_outbound(now_unix)?;
    if !is_allowed_outbound_endpoint(&job.channel, endpoint_url) {
        let (outcome, _) = hub
            .fail_outbound(&job.delivery_id, "disallowed_outbound_endpoint", now_unix)
            .unwrap_or(("dead_letter", job.clone()));
        return Some(OutboundDispatchResult {
            delivery_id: job.delivery_id,
            channel: job.channel,
            outcome: outcome.to_string(),
            http_status: None,
            detail: "disallowed_outbound_endpoint".to_string(),
        });
    }

    let body = build_platform_outbound_body(&job).to_json_string();
    let send_res = post_outbound_json(endpoint_url, auth_token, body.as_bytes());
    match send_res {
        Ok(status) if (200..300).contains(&status) => {
            hub.ack_outbound(&job.delivery_id);
            Some(OutboundDispatchResult {
                delivery_id: job.delivery_id,
                channel: job.channel,
                outcome: "delivered".to_string(),
                http_status: Some(status),
                detail: format!("HTTP {status}"),
            })
        }
        Ok(status) => {
            let reason = if status == 429 {
                "rate_limit_429".to_string()
            } else {
                format!("http_{status}")
            };
            let (outcome, _) = hub
                .fail_outbound(&job.delivery_id, &reason, now_unix)
                .unwrap_or(("dead_letter", job.clone()));
            Some(OutboundDispatchResult {
                delivery_id: job.delivery_id,
                channel: job.channel,
                outcome: outcome.to_string(),
                http_status: Some(status),
                detail: reason,
            })
        }
        Err(err) => {
            let (outcome, _) = hub
                .fail_outbound(&job.delivery_id, &err, now_unix)
                .unwrap_or(("dead_letter", job.clone()));
            Some(OutboundDispatchResult {
                delivery_id: job.delivery_id,
                channel: job.channel,
                outcome: outcome.to_string(),
                http_status: None,
                detail: err,
            })
        }
    }
}

fn post_outbound_json(url: &str, auth_token: Option<&str>, body: &[u8]) -> Result<u16, String> {
    if let Some(rest) = url.strip_prefix("http://") {
        let (host_port, path) = match rest.find('/') {
            Some(i) => (&rest[..i], &rest[i..]),
            None => (rest, "/"),
        };
        let mut stream =
            TcpStream::connect(host_port).map_err(|e| format!("connect_failed: {e}"))?;
        let _ = stream.set_read_timeout(Some(Duration::from_secs(10)));
        let _ = stream.set_write_timeout(Some(Duration::from_secs(5)));
        let mut req = format!(
            "POST {path} HTTP/1.1\r\nHost: {host_port}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n",
            body.len()
        );
        if let Some(tok) = auth_token.map(str::trim).filter(|s| !s.is_empty()) {
            req.push_str(&format!("Authorization: Bearer {tok}\r\n"));
        }
        req.push_str("\r\n");
        let mut wire = req.into_bytes();
        wire.extend_from_slice(body);
        stream
            .write_all(&wire)
            .and_then(|_| stream.flush())
            .map_err(|e| format!("write_failed: {e}"))?;
        let mut reader = BufReader::new(stream);
        let mut status_line = String::new();
        reader
            .read_line(&mut status_line)
            .map_err(|e| format!("read_failed: {e}"))?;
        return status_line
            .split_whitespace()
            .nth(1)
            .and_then(|s| s.parse::<u16>().ok())
            .ok_or_else(|| "malformed_http_status".to_string());
    }

    // HTTPS transport via stdin-fed curl config (zero credentials in argv)
    let escaped_url = url.replace(['\\', '"', '\r', '\n'], "");
    let body_str = std::str::from_utf8(body).map_err(|_| "non_utf8_body".to_string())?;
    let escaped_body = body_str.replace('\\', "\\\\").replace('"', "\\\"");
    let mut cfg = format!(
        "url = \"{escaped_url}\"\nrequest = \"POST\"\nheader = \"Content-Type: application/json\"\ndata-raw = \"{escaped_body}\"\n"
    );
    if let Some(tok) = auth_token.map(str::trim).filter(|s| !s.is_empty()) {
        let clean = tok.replace(['\\', '"', '\r', '\n'], "");
        cfg.push_str(&format!("header = \"Authorization: Bearer {clean}\"\n"));
    }
    let mut child = Command::new("/usr/bin/curl")
        .args([
            "--silent",
            "--show-error",
            "--proto",
            "=https",
            "--tlsv1.2",
            "--max-time",
            "10",
            "-w",
            "\n%{http_code}",
            "-K",
            "-",
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| format!("curl_spawn_failed: {e}"))?;
    if let Some(mut stdin) = child.stdin.take() {
        let _ = stdin.write_all(cfg.as_bytes());
    }
    let output = child
        .wait_with_output()
        .map_err(|e| format!("curl_wait_failed: {e}"))?;
    if !output.status.success() {
        return Err(format!("curl_status_{}", output.status));
    }
    let stdout = output.stdout;
    let split = stdout
        .iter()
        .rposition(|&b| b == b'\n')
        .ok_or_else(|| "missing_status_trailer".to_string())?;
    std::str::from_utf8(&stdout[split + 1..])
        .ok()
        .and_then(|s| s.trim().parse::<u16>().ok())
        .ok_or_else(|| "invalid_status_code".to_string())
}
