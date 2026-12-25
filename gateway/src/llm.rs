//! Phase 4A Native Rust Direct LLM Client (`llama.cpp` / `strix-llm` OpenAI-compatible)
//! with Provider Circuit Breaker and Automatic Local Rate-Limit Fallback.
//!
//! Allows `curie-gateway` to serve Python-free local inference turns directly against
//! a local `llama.cpp` or `strix-llm` loopback server (`/v1/chat/completions`),
//! supporting both non-streaming JSON replies and zero-buffering SSE token streaming.

use std::io::{BufRead, BufReader, Write};
use std::net::TcpStream;
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use curie_presence::json::{parse_json, JsonValue};
use curie_presence::state::now_iso_utc;

use crate::kernel::{classify_turn, MemoryTurn};
use crate::policy::{evaluate_privacy_route, ActionPreviewStore};
use crate::sandbox::run_sandboxed_command;
use crate::upstream::LoopbackUpstream;
use crate::vault::load_provider_api_key;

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

    /// Phase 4C: Opt-in Privacy-Gated Free Cloud Fast Lane turn executor.
    ///
    /// Hard invariants:
    ///   1. Evaluates `evaluate_privacy_route` first; any private domain or disabled/kill-switch
    ///      state stays strictly local with zero cloud I/O.
    ///   2. Allows ONLY free NVIDIA Nemotron or OpenRouter `:free` models.
    ///   3. Loads API keys strictly from Curie's `0600` encrypted Fernet Vault (never plaintext).
    ///   4. On HTTP 429 or transport failure, trips `cloud_breaker` and automatically falls back
    ///      to local inference with explicit provider/fallback disclosure.
    #[allow(clippy::too_many_arguments)]
    pub fn complete_with_fast_lane(
        &self,
        owner_id: &str,
        user_message: &str,
        context_flags: &JsonValue,
        cloud_snapshot: &JsonValue,
        vault_path: &Path,
        vault_key_b64: Option<&str>,
        cloud_endpoint_override: Option<&str>,
    ) -> Result<FastLaneOutcome, String> {
        let decision = evaluate_privacy_route(user_message, context_flags, cloud_snapshot);
        if !decision.eligible {
            let local = self.complete_local(user_message, &[])?;
            return Ok(FastLaneOutcome {
                reply: local,
                route: "local".to_string(),
                provider: "Curie Local Runtime".to_string(),
                blocked_domains: decision.blocked_domains,
                fallback_reason: Some(decision.reason),
            });
        }

        let provider_key = if decision
            .provider
            .to_ascii_lowercase()
            .contains("openrouter")
        {
            "openrouter"
        } else {
            "nvidia_nim"
        };
        if !is_allowed_free_cloud_model(provider_key, &decision.model) {
            let local = self.complete_local(user_message, &[])?;
            return Ok(FastLaneOutcome {
                reply: local,
                route: "local_fallback".to_string(),
                provider: "Curie Local Runtime".to_string(),
                blocked_domains: vec!["paid_model_forbidden".to_string()],
                fallback_reason: Some(
                    "Only free NVIDIA Nemotron / OpenRouter :free models are allowed".to_string(),
                ),
            });
        }

        if !self.cloud_breaker.allow_call() {
            let local = self.complete_local(user_message, &[])?;
            return Ok(FastLaneOutcome {
                reply: local,
                route: "local_fallback".to_string(),
                provider: "Curie Local Runtime".to_string(),
                blocked_domains: Vec::new(),
                fallback_reason: Some("cloud_circuit_breaker_open".to_string()),
            });
        }

        let aliases: &[&str] = if provider_key == "openrouter" {
            &["fast-lane-openrouter", "openrouter"]
        } else {
            &["fast-lane-nvidia", "nvidia_nim"]
        };
        let api_key = match load_provider_api_key(owner_id, aliases, vault_path, vault_key_b64) {
            Ok(Some(k)) => k,
            _ => {
                let local = self.complete_local(user_message, &[])?;
                return Ok(FastLaneOutcome {
                    reply: local,
                    route: "local_fallback".to_string(),
                    provider: "Curie Local Runtime".to_string(),
                    blocked_domains: Vec::new(),
                    fallback_reason: Some("vault_key_unavailable".to_string()),
                });
            }
        };

        let target_url = match cloud_endpoint_override
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            Some(url) => url.to_string(),
            None if provider_key == "openrouter" => {
                "https://openrouter.ai/api/v1/chat/completions".to_string()
            }
            None => "https://integrate.api.nvidia.com/v1/chat/completions".to_string(),
        };

        let started = Instant::now();
        // Public casual prompt only — NEVER include history, memory, or tool evidence.
        let cloud_body = JsonValue::object([
            ("model", JsonValue::from(decision.model.as_str())),
            ("stream", JsonValue::from(false)),
            (
                "messages",
                JsonValue::Array(vec![JsonValue::object([
                    ("role", JsonValue::from("user")),
                    ("content", JsonValue::from(user_message)),
                ])]),
            ),
        ])
        .to_json_string()
        .into_bytes();

        match call_cloud_openai_endpoint(&target_url, &api_key, &cloud_body) {
            Ok((200, resp_bytes)) => {
                if let Some(parsed) = std::str::from_utf8(&resp_bytes)
                    .ok()
                    .and_then(|s| parse_json(s).ok())
                {
                    if let Some(content) = extract_openai_content(&parsed) {
                        let model = parsed
                            .get("model")
                            .and_then(JsonValue::as_str)
                            .unwrap_or(&decision.model)
                            .to_string();
                        self.cloud_breaker.record_success();
                        return Ok(FastLaneOutcome {
                            reply: LlmReply {
                                text: content,
                                model_used: model,
                                processing_time_ms: started.elapsed().as_secs_f64() * 1000.0,
                                route: "cloud_fast_lane".to_string(),
                                provider: decision.provider.clone(),
                            },
                            route: "cloud_fast_lane".to_string(),
                            provider: decision.provider,
                            blocked_domains: Vec::new(),
                            fallback_reason: None,
                        });
                    }
                }
                self.cloud_breaker.record_failure(false);
                let local = self.complete_local(user_message, &[])?;
                Ok(FastLaneOutcome {
                    reply: local,
                    route: "local_fallback".to_string(),
                    provider: "Curie Local Runtime".to_string(),
                    blocked_domains: Vec::new(),
                    fallback_reason: Some("cloud_invalid_response".to_string()),
                })
            }
            Ok((429, _)) => {
                self.cloud_breaker.record_failure(true);
                let local = self.complete_local(user_message, &[])?;
                Ok(FastLaneOutcome {
                    reply: local,
                    route: "local_fallback".to_string(),
                    provider: "Curie Local Runtime".to_string(),
                    blocked_domains: Vec::new(),
                    fallback_reason: Some("rate_limit_429".to_string()),
                })
            }
            Ok((status, _)) => {
                self.cloud_breaker.record_failure(false);
                let local = self.complete_local(user_message, &[])?;
                Ok(FastLaneOutcome {
                    reply: local,
                    route: "local_fallback".to_string(),
                    provider: "Curie Local Runtime".to_string(),
                    blocked_domains: Vec::new(),
                    fallback_reason: Some(format!("cloud_http_{status}")),
                })
            }
            Err(_) => {
                self.cloud_breaker.record_failure(false);
                let local = self.complete_local(user_message, &[])?;
                Ok(FastLaneOutcome {
                    reply: local,
                    route: "local_fallback".to_string(),
                    provider: "Curie Local Runtime".to_string(),
                    blocked_domains: Vec::new(),
                    fallback_reason: Some("cloud_transport_error".to_string()),
                })
            }
        }
    }

    /// Phase 3D: Bounded multi-step read-only tool-planning turn loop.
    ///
    /// - Mutating intents are intercepted by `classify_turn` BEFORE any tool runs and
    ///   routed to an immutable owner-bound SHA-256 preview in `ActionPreviewStore`.
    /// - Read-only tool calls proposed by the local LLM (`{"tool_call":{"program":...,"args":[...]}}`)
    ///   execute through the shell-free `sandbox::run_sandboxed_command` allowlist for at most
    ///   `max_steps` (capped at 3) iterations.
    pub fn run_tool_planning_turn(
        &self,
        owner_id: &str,
        user_message: &str,
        history: &[MemoryTurn],
        workspace_root: &Path,
        previews: &ActionPreviewStore,
        max_steps: usize,
    ) -> Result<ToolPlanningOutcome, String> {
        let classification = classify_turn(user_message);
        if classification.requires_preview {
            let payload = JsonValue::object([
                ("intent", JsonValue::from(classification.intent)),
                ("risk_tier", JsonValue::from(classification.risk)),
                ("prompt", JsonValue::from(user_message)),
            ]);
            let rec = previews.create(
                owner_id,
                classification.intent,
                &format!("Approval required for {}", classification.intent),
                &payload,
                Duration::from_secs(1800),
            );
            return Ok(ToolPlanningOutcome {
                status: "approval_needed".to_string(),
                text: format!(
                    "Action '{}' requires owner approval before execution (preview {}).",
                    classification.intent, rec.id
                ),
                model_used: self.model_name.clone(),
                intent: classification.intent.to_string(),
                preview_id: Some(rec.id),
                payload_hash: Some(rec.payload_hash),
                tool_trace: Vec::new(),
            });
        }

        let steps_cap = max_steps.clamp(1, 3);
        let mut scratch: Vec<MemoryTurn> = history.to_vec();
        let mut current_prompt = user_message.to_string();
        let mut trace = Vec::new();

        for step_idx in 1..=steps_cap {
            let reply = self.complete_local(&current_prompt, &scratch)?;

            if let Some((program, args)) = parse_tool_call_directive(&reply.text) {
                let exec =
                    run_sandboxed_command(&program, &args, workspace_root, Duration::from_secs(5));
                let observation = match exec {
                    Ok(out) => {
                        let code = out.exit_code.unwrap_or(-1);
                        trace.push(JsonValue::object([
                            ("step", JsonValue::from(step_idx as i64)),
                            ("program", JsonValue::from(program.as_str())),
                            ("ok", JsonValue::from(out.ok)),
                            ("exit_code", JsonValue::from(code as i64)),
                            ("stdout", JsonValue::from(out.stdout.as_str())),
                            ("stderr", JsonValue::from(out.stderr.as_str())),
                        ]));
                        format!(
                            "Tool `{program}` exited {code}:\nstdout: {}\nstderr: {}",
                            out.stdout, out.stderr
                        )
                    }
                    Err(err) => {
                        trace.push(JsonValue::object([
                            ("step", JsonValue::from(step_idx as i64)),
                            ("program", JsonValue::from(program.as_str())),
                            ("ok", JsonValue::from(false)),
                            ("error", JsonValue::from(err.message())),
                        ]));
                        format!("Tool `{program}` refused by sandbox: {}", err.message())
                    }
                };
                scratch.push(MemoryTurn {
                    role: "user".to_string(),
                    content: current_prompt,
                    timestamp: now_iso_utc(),
                });
                scratch.push(MemoryTurn {
                    role: "assistant".to_string(),
                    content: reply.text,
                    timestamp: now_iso_utc(),
                });
                current_prompt = format!(
                    "Tool observation:\n{observation}\nNow provide the concise final answer to the user."
                );
            } else {
                return Ok(ToolPlanningOutcome {
                    status: "completed".to_string(),
                    text: reply.text,
                    model_used: reply.model_used,
                    intent: classification.intent.to_string(),
                    preview_id: None,
                    payload_hash: None,
                    tool_trace: trace,
                });
            }
        }

        // One final synthesis turn if max_steps tool calls were exhausted
        let final_reply = self.complete_local(&current_prompt, &scratch)?;
        Ok(ToolPlanningOutcome {
            status: "completed".to_string(),
            text: final_reply.text,
            model_used: final_reply.model_used,
            intent: classification.intent.to_string(),
            preview_id: None,
            payload_hash: None,
            tool_trace: trace,
        })
    }
}

#[derive(Debug, Clone)]
pub struct FastLaneOutcome {
    pub reply: LlmReply,
    pub route: String,
    pub provider: String,
    pub blocked_domains: Vec<String>,
    pub fallback_reason: Option<String>,
}

impl FastLaneOutcome {
    pub fn to_json(&self) -> JsonValue {
        JsonValue::object([
            ("text", JsonValue::from(self.reply.text.as_str())),
            (
                "model_used",
                JsonValue::from(self.reply.model_used.as_str()),
            ),
            (
                "processing_time_ms",
                JsonValue::from(self.reply.processing_time_ms),
            ),
            ("route", JsonValue::from(self.route.as_str())),
            ("provider", JsonValue::from(self.provider.as_str())),
            (
                "blocked_domains",
                JsonValue::Array(
                    self.blocked_domains
                        .iter()
                        .map(|d| JsonValue::from(d.as_str()))
                        .collect(),
                ),
            ),
            (
                "fallback_reason",
                JsonValue::from(self.fallback_reason.clone()),
            ),
            ("timestamp", JsonValue::from(now_iso_utc())),
        ])
    }
}

#[derive(Debug, Clone)]
pub struct ToolPlanningOutcome {
    pub status: String,
    pub text: String,
    pub model_used: String,
    pub intent: String,
    pub preview_id: Option<String>,
    pub payload_hash: Option<String>,
    pub tool_trace: Vec<JsonValue>,
}

impl ToolPlanningOutcome {
    pub fn to_json(&self) -> JsonValue {
        JsonValue::object([
            ("status", JsonValue::from(self.status.as_str())),
            ("text", JsonValue::from(self.text.as_str())),
            ("model_used", JsonValue::from(self.model_used.as_str())),
            ("intent", JsonValue::from(self.intent.as_str())),
            ("preview_id", JsonValue::from(self.preview_id.clone())),
            ("payload_hash", JsonValue::from(self.payload_hash.clone())),
            ("tool_trace", JsonValue::Array(self.tool_trace.clone())),
            ("timestamp", JsonValue::from(now_iso_utc())),
        ])
    }
}

/// Strictly enforces free-only model allowlist for NVIDIA Nemotron and OpenRouter.
pub fn is_allowed_free_cloud_model(provider: &str, model: &str) -> bool {
    let m = model.trim().to_ascii_lowercase();
    match provider {
        "openrouter" => m.ends_with(":free") && !m.is_empty(),
        "nvidia_nim" | "nvidia" => m.starts_with("nvidia/") && m.contains("nemotron"),
        _ => false,
    }
}

fn parse_tool_call_directive(text: &str) -> Option<(String, Vec<String>)> {
    let trimmed = text.trim();
    if !trimmed.starts_with('{') || !trimmed.ends_with('}') {
        return None;
    }
    let parsed = parse_json(trimmed).ok()?;
    let call = parsed.get("tool_call")?.as_object()?;
    let program = call
        .get("program")
        .and_then(JsonValue::as_str)?
        .trim()
        .to_string();
    if program.is_empty() {
        return None;
    }
    let args = call
        .get("args")
        .and_then(JsonValue::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(|v| v.as_str().map(ToString::to_string))
                .collect()
        })
        .unwrap_or_default();
    Some((program, args))
}

/// Sends an OpenAI-compatible POST to either a loopback HTTP test endpoint OR an
/// allowlisted HTTPS cloud provider (`integrate.api.nvidia.com` / `openrouter.ai`)
/// using `/usr/bin/curl -K -` so the Bearer key is passed via stdin and never appears in argv.
fn call_cloud_openai_endpoint(
    target_url: &str,
    api_key: &str,
    body: &[u8],
) -> Result<(u16, Vec<u8>), String> {
    if target_url.starts_with("http://127.0.0.1") || target_url.starts_with("http://localhost") {
        let rest = target_url
            .strip_prefix("http://")
            .ok_or_else(|| "invalid loopback url".to_string())?;
        let (host_port, path) = match rest.find('/') {
            Some(idx) => (&rest[..idx], &rest[idx..]),
            None => (rest, "/v1/chat/completions"),
        };
        let upstream =
            LoopbackUpstream::parse(&format!("http://{host_port}"), Some(api_key.to_string()))?;
        let resp = upstream.forward_json("POST", path, Some(body), Duration::from_secs(20))?;
        return Ok((resp.status, resp.body));
    }

    let allowed_https = target_url.starts_with("https://integrate.api.nvidia.com/")
        || target_url.starts_with("https://openrouter.ai/");
    if !allowed_https {
        return Err(
            "Cloud endpoint is not on the free NVIDIA/OpenRouter HTTPS allowlist".to_string(),
        );
    }

    // Pass Authorization header via curl stdin config (`-K -`) so the API key never enters argv.
    let escaped_key = api_key.replace(['\\', '"', '\r', '\n'], "");
    let escaped_url = target_url.replace(['\\', '"', '\r', '\n'], "");
    let body_str = std::str::from_utf8(body).map_err(|_| "non-UTF8 body".to_string())?;
    let escaped_body = body_str.replace('\\', "\\\\").replace('"', "\\\"");

    let mut child = Command::new("/usr/bin/curl")
        .args([
            "--silent",
            "--show-error",
            "--proto",
            "=https",
            "--tlsv1.2",
            "--max-time",
            "20",
            "-w",
            "\n%{http_code}",
            "-K",
            "-",
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| format!("failed to spawn curl: {e}"))?;

    if let Some(mut stdin) = child.stdin.take() {
        let cfg = format!(
            "url = \"{escaped_url}\"\n\
             request = \"POST\"\n\
             header = \"Content-Type: application/json\"\n\
             header = \"Authorization: Bearer {escaped_key}\"\n\
             data-raw = \"{escaped_body}\"\n"
        );
        let _ = stdin.write_all(cfg.as_bytes());
    }

    let output = child
        .wait_with_output()
        .map_err(|e| format!("curl wait failed: {e}"))?;
    if !output.status.success() {
        return Err(format!("curl exited with status {}", output.status));
    }
    let stdout = output.stdout;
    let split_idx = stdout
        .iter()
        .rposition(|&b| b == b'\n')
        .ok_or_else(|| "missing curl status trailer".to_string())?;
    let status_str = std::str::from_utf8(&stdout[split_idx + 1..])
        .map_err(|_| "invalid curl status code".to_string())?
        .trim();
    let status = status_str
        .parse::<u16>()
        .map_err(|_| format!("unparseable HTTP status: {status_str}"))?;
    Ok((status, stdout[..split_idx].to_vec()))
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
