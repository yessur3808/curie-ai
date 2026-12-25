//! Phase 4A Native Rust Direct LLM Client (`llama.cpp` / `strix-llm` OpenAI-compatible)
//! with Provider Circuit Breaker and Automatic Local Rate-Limit Fallback.
//!
//! Allows `curie-gateway` to serve Python-free local inference turns directly against
//! a local `llama.cpp` or `strix-llm` loopback server (`/v1/chat/completions`),
//! supporting both non-streaming JSON replies and zero-buffering SSE token streaming.

use std::io::{BufRead, BufReader, Write};
use std::net::TcpStream;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use curie_presence::json::{parse_json, JsonValue};
use curie_presence::state::now_iso_utc;

use crate::kernel::MemoryTurn;
use crate::upstream::LoopbackUpstream;

#[derive(Debug, Clone)]
pub struct LlmReply {
    pub text: String,
    pub model_used: String,
    pub processing_time_ms: f64,
    pub route: String,
    pub provider: String,
}

#[derive(Debug)]
struct BreakerInner {
    failure_threshold: u32,
    cooldown: Duration,
    consecutive_failures: u32,
    opened_until: Option<Instant>,
    total_calls: u64,
    total_failures: u64,
    rate_limit_fallbacks: u64,
}

#[derive(Clone)]
pub struct ProviderCircuitBreaker {
    inner: Arc<Mutex<BreakerInner>>,
}

impl ProviderCircuitBreaker {
    pub fn new(failure_threshold: u32, cooldown: Duration) -> Self {
        Self {
            inner: Arc::new(Mutex::new(BreakerInner {
                failure_threshold: failure_threshold.max(1),
                cooldown,
                consecutive_failures: 0,
                opened_until: None,
                total_calls: 0,
                total_failures: 0,
                rate_limit_fallbacks: 0,
            })),
        }
    }

    pub fn allow_call(&self) -> bool {
        let now = Instant::now();
        let mut guard = self.inner.lock().expect("breaker lock poisoned");
        if let Some(until) = guard.opened_until {
            if now < until {
                return false;
            }
            guard.opened_until = None;
            guard.consecutive_failures = 0;
        }
        guard.total_calls += 1;
        true
    }

    pub fn record_success(&self) {
        let mut guard = self.inner.lock().expect("breaker lock poisoned");
        guard.consecutive_failures = 0;
        guard.opened_until = None;
    }

    pub fn record_failure(&self, is_rate_limit: bool) {
        let mut guard = self.inner.lock().expect("breaker lock poisoned");
        guard.total_failures += 1;
        guard.consecutive_failures += 1;
        if is_rate_limit {
            guard.rate_limit_fallbacks += 1;
            guard.opened_until = Some(Instant::now() + guard.cooldown);
        } else if guard.consecutive_failures >= guard.failure_threshold {
            guard.opened_until = Some(Instant::now() + guard.cooldown);
        }
    }

    pub fn is_open(&self) -> bool {
        let now = Instant::now();
        let guard = self.inner.lock().expect("breaker lock poisoned");
        guard.opened_until.is_some_and(|until| now < until)
    }

    pub fn snapshot_json(&self) -> JsonValue {
        let now = Instant::now();
        let guard = self.inner.lock().expect("breaker lock poisoned");
        let open = guard.opened_until.is_some_and(|until| now < until);
        JsonValue::object([
            (
                "state",
                JsonValue::from(if open { "open" } else { "closed" }),
            ),
            (
                "consecutive_failures",
                JsonValue::from(guard.consecutive_failures as i64),
            ),
            ("total_calls", JsonValue::from(guard.total_calls as i64)),
            (
                "total_failures",
                JsonValue::from(guard.total_failures as i64),
            ),
            (
                "rate_limit_fallbacks",
                JsonValue::from(guard.rate_limit_fallbacks as i64),
            ),
        ])
    }
}

#[derive(Clone)]
pub struct DirectLlmClient {
    pub local_endpoint: LoopbackUpstream,
    pub model_name: String,
    pub system_prompt: String,
    pub local_breaker: ProviderCircuitBreaker,
    pub cloud_breaker: ProviderCircuitBreaker,
}

impl DirectLlmClient {
    pub fn new(local_url: &str, model_name: Option<String>) -> Result<Self, String> {
        let local_endpoint = LoopbackUpstream::parse(local_url, None)?;
        Ok(Self {
            local_endpoint,
            model_name: model_name
                .filter(|s| !s.trim().is_empty())
                .unwrap_or_else(|| "local-gguf".to_string()),
            system_prompt: "You are Curie, a helpful, concise, local-first AI assistant."
                .to_string(),
            local_breaker: ProviderCircuitBreaker::new(3, Duration::from_secs(15)),
            cloud_breaker: ProviderCircuitBreaker::new(2, Duration::from_secs(60)),
        })
    }

    fn build_openai_body(
        &self,
        user_message: &str,
        history: &[MemoryTurn],
        stream: bool,
    ) -> Vec<u8> {
        let mut messages = Vec::with_capacity(history.len() + 2);
        messages.push(JsonValue::object([
            ("role", JsonValue::from("system")),
            ("content", JsonValue::from(self.system_prompt.as_str())),
        ]));
        for turn in history {
            messages.push(JsonValue::object([
                ("role", JsonValue::from(turn.role.as_str())),
                ("content", JsonValue::from(turn.content.as_str())),
            ]));
        }
        messages.push(JsonValue::object([
            ("role", JsonValue::from("user")),
            ("content", JsonValue::from(user_message)),
        ]));
        JsonValue::object([
            ("model", JsonValue::from(self.model_name.as_str())),
            ("stream", JsonValue::from(stream)),
            ("messages", JsonValue::Array(messages)),
        ])
        .to_json_string()
        .into_bytes()
    }

    pub fn complete_local(
        &self,
        user_message: &str,
        history: &[MemoryTurn],
    ) -> Result<LlmReply, String> {
        if !self.local_breaker.allow_call() {
            return Err("Local LLM circuit breaker is open; retry shortly".to_string());
        }
        let started = Instant::now();
        let body = self.build_openai_body(user_message, history, false);
        match self.local_endpoint.forward_json(
            "POST",
            "/v1/chat/completions",
            Some(&body),
            Duration::from_secs(60),
        ) {
            Ok(resp) if resp.status == 200 => {
                let parsed = LoopbackUpstream::parse_json_response(&resp)
                    .ok_or_else(|| "Local LLM returned invalid JSON".to_string())?;
                let content = extract_openai_content(&parsed).ok_or_else(|| {
                    "Local LLM response missing choices[0].message.content".to_string()
                })?;
                let model = parsed
                    .get("model")
                    .and_then(JsonValue::as_str)
                    .unwrap_or(&self.model_name)
                    .to_string();
                self.local_breaker.record_success();
                Ok(LlmReply {
                    text: content,
                    model_used: model,
                    processing_time_ms: started.elapsed().as_secs_f64() * 1000.0,
                    route: "local".to_string(),
                    provider: "Curie Direct Rust LLM (local)".to_string(),
                })
            }
            Ok(resp) => {
                self.local_breaker.record_failure(resp.status == 429);
                Err(format!("Local LLM returned HTTP {}", resp.status))
            }
            Err(err) => {
                self.local_breaker.record_failure(false);
                Err(err)
            }
        }
    }

    /// Streams OpenAI SSE deltas from local `llama.cpp` / `strix-llm` and translates
    /// them directly into Curie's canonical `event: delta` / `event: done` SSE stream.
    pub fn stream_local_to_curie_sse(
        &self,
        user_message: &str,
        history: &[MemoryTurn],
        client: &mut TcpStream,
    ) -> Result<String, String> {
        if !self.local_breaker.allow_call() {
            return Err("Local LLM circuit breaker is open; retry shortly".to_string());
        }
        let started = Instant::now();
        let body = self.build_openai_body(user_message, history, true);
        let mut upstream = TcpStream::connect(&self.local_endpoint.host_port)
            .map_err(|e| format!("local llm connect failed: {e}"))?;
        upstream
            .set_read_timeout(Some(Duration::from_secs(60)))
            .map_err(|e| e.to_string())?;
        upstream
            .set_write_timeout(Some(Duration::from_secs(5)))
            .map_err(|e| e.to_string())?;

        let full_path = format!("{}/v1/chat/completions", self.local_endpoint.base_path);
        let mut wire = format!(
            "POST {full_path} HTTP/1.1\r\nHost: {}\r\nAccept: text/event-stream\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            self.local_endpoint.host_port,
            body.len()
        )
        .into_bytes();
        wire.extend_from_slice(&body);
        upstream
            .write_all(&wire)
            .and_then(|_| upstream.flush())
            .map_err(|e| {
                self.local_breaker.record_failure(false);
                format!("local llm write failed: {e}")
            })?;

        let mut reader = BufReader::new(upstream);
        let mut status_line = String::new();
        reader
            .read_line(&mut status_line)
            .map_err(|e| e.to_string())?;
        let status = status_line
            .split_whitespace()
            .nth(1)
            .and_then(|s| s.parse::<u16>().ok())
            .unwrap_or(502);
        loop {
            let mut line = String::new();
            let n = reader.read_line(&mut line).map_err(|e| e.to_string())?;
            if n == 0 || line == "\r\n" || line == "\n" {
                break;
            }
        }
        if status != 200 {
            self.local_breaker.record_failure(status == 429);
            return Err(format!("Local LLM stream returned HTTP {status}"));
        }

        let header = "HTTP/1.1 200 OK\r\n\
Content-Type: text/event-stream\r\n\
Cache-Control: no-store\r\n\
X-Accel-Buffering: no\r\n\
X-Content-Type-Options: nosniff\r\n\
Connection: close\r\n\r\n";
        client
            .write_all(header.as_bytes())
            .and_then(|_| client.flush())
            .map_err(|e| e.to_string())?;

        let mut accumulated = String::new();
        let mut model_used = self.model_name.clone();
        loop {
            let mut line = String::new();
            let n = reader.read_line(&mut line).map_err(|e| e.to_string())?;
            if n == 0 {
                break;
            }
            let trimmed = line.trim();
            let Some(data) = trimmed.strip_prefix("data:") else {
                continue;
            };
            let payload = data.trim();
            if payload == "[DONE]" {
                break;
            }
            if let Ok(parsed) = parse_json(payload) {
                if let Some(m) = parsed.get("model").and_then(JsonValue::as_str) {
                    model_used = m.to_string();
                }
                if let Some(delta) = extract_openai_delta(&parsed) {
                    if !delta.is_empty() {
                        accumulated.push_str(&delta);
                        let frame = format!(
                            "event: delta\ndata: {}\n\n",
                            JsonValue::object([("text", JsonValue::from(delta))]).to_json_string()
                        );
                        client
                            .write_all(frame.as_bytes())
                            .and_then(|_| client.flush())
                            .map_err(|e| e.to_string())?;
                    }
                }
            }
        }

        self.local_breaker.record_success();
        let done_json = JsonValue::object([
            ("text", JsonValue::from(accumulated.as_str())),
            ("timestamp", JsonValue::from(now_iso_utc())),
            ("model_used", JsonValue::from(model_used)),
            (
                "processing_time_ms",
                JsonValue::from(started.elapsed().as_secs_f64() * 1000.0),
            ),
            ("route", JsonValue::from("local")),
        ])
        .to_json_string();
        client
            .write_all(format!("event: done\ndata: {done_json}\n\n").as_bytes())
            .and_then(|_| client.flush())
            .map_err(|e| e.to_string())?;
        Ok(accumulated)
    }

    pub fn status_json(&self) -> JsonValue {
        JsonValue::object([
            ("runtime", JsonValue::from("rust-direct-llm")),
            (
                "local_endpoint",
                JsonValue::from(self.local_endpoint.raw_url.as_str()),
            ),
            ("model_name", JsonValue::from(self.model_name.as_str())),
            ("local_breaker", self.local_breaker.snapshot_json()),
            ("cloud_breaker", self.cloud_breaker.snapshot_json()),
        ])
    }
}

pub fn extract_openai_content(parsed: &JsonValue) -> Option<String> {
    let choices = parsed.get("choices")?.as_array()?;
    let first = choices.first()?;
    let msg = first.get("message")?;
    msg.get("content")
        .and_then(JsonValue::as_str)
        .map(ToString::to_string)
}

pub fn extract_openai_delta(parsed: &JsonValue) -> Option<String> {
    let choices = parsed.get("choices")?.as_array()?;
    let first = choices.first()?;
    let delta = first.get("delta")?;
    delta
        .get("content")
        .and_then(JsonValue::as_str)
        .map(ToString::to_string)
}
