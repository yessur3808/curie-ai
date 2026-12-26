//! Unified Phase 1 Rust HTTP/1.1 + SSE API Gateway (`curie-gateway`).
//!
//! Serves:
//!   - `GET /health` (unauthenticated health + admission + RSS metrics)
//!   - `GET /metrics` (authenticated latency p50/p95 µs, throughput, RSS)
//!   - `POST /chat` (validation, admission control, idempotency replay, upstream proxy)
//!   - `POST /chat/stream` (validation, SSE streaming passthrough)
//!   - `GET /capabilities` (authenticated proxy or local gateway capability summary)
//!   - `GET /`, `/styles.css`, `/app.js`, `/state.js`, `/contract_adapter.js`, `/orb_renderer.js`
//!     and `/api/presence/*` (embedded Rust Presence HUD & control center)

use std::collections::HashMap;
use std::fs;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

use curie_presence::companion_bff::{
    generate_csrf_nonce, validate_browser_csrf, CompanionBffClient,
};
use curie_presence::guards::{contains_forbidden_secret_field, inspect_pilot_sensitive_input};
use curie_presence::json::{parse_json, JsonValue};
use curie_presence::state::{now_iso_utc, PresenceStore};

use crate::admission::{validate_chat_request, AdmissionCoordinator, AdmissionOutcome};
use crate::auth::authorize_request;
use crate::connectors::{
    dispatch_next_outbound, unix_now_secs, verify_line_signature, verify_meta_signature,
    verify_slack_signature, verify_telegram_secret, ConnectorHub, InboundEnvelope, IngestOutcome,
};
use crate::infisical::InfisicalClient;
use crate::kernel::{classify_turn, SessionMemoryStore};
use crate::llm::DirectLlmClient;
use crate::metrics::GatewayMetrics;
use crate::policy::{evaluate_privacy_route, ActionPreviewStore};
use crate::sandbox::run_sandboxed_command;
use crate::scheduler::CronScheduler;
use crate::upstream::LoopbackUpstream;
use crate::vault::{default_vault_store_path, vault_status_for_owner};
use crate::ws::{
    authorize_ws_upgrade, extract_query_param, handle_ws_chat_session, is_allowed_ws_origin,
};

const MAX_BODY_BYTES: usize = 270_000;
const MAX_MULTIPART_BODY_BYTES: usize = 15 * 1024 * 1024;
const CSP_HEADER: &str = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'";

#[derive(Clone)]
pub struct GatewayConfig {
    pub host: String,
    pub port: u16,
    pub web_dir: PathBuf,
    pub workspace_root: PathBuf,
    pub state_dir: PathBuf,
    pub api_auth_token: Option<String>,
    pub upstream: Option<LoopbackUpstream>,
    pub direct_llm: Option<DirectLlmClient>,
    pub companion_bff: Option<CompanionBffClient>,
    pub max_inflight: usize,
    pub max_per_owner: usize,
    pub lease_ttl: Duration,
    pub replay_ttl: Duration,
}

#[derive(Clone)]
struct SharedGateway {
    cfg: GatewayConfig,
    admission: AdmissionCoordinator,
    metrics: GatewayMetrics,
    presence: PresenceStore,
    previews: ActionPreviewStore,
    connectors: ConnectorHub,
    memory: SessionMemoryStore,
    scheduler: CronScheduler,
    csrf_token: String,
    req_seq: Arc<AtomicU64>,
}

pub struct RunningGateway {
    pub addr: SocketAddr,
    shutdown: Arc<AtomicBool>,
    handle: Option<thread::JoinHandle<()>>,
}

impl RunningGateway {
    pub fn stop(mut self) {
        self.shutdown.store(true, Ordering::SeqCst);
        let _ = TcpStream::connect(self.addr);
        if let Some(h) = self.handle.take() {
            let _ = h.join();
        }
    }
}

impl Drop for RunningGateway {
    fn drop(&mut self) {
        self.shutdown.store(true, Ordering::SeqCst);
        let _ = TcpStream::connect(self.addr);
        if let Some(h) = self.handle.take() {
            let _ = h.join();
        }
    }
}

pub fn start_gateway(
    cfg: GatewayConfig,
    presence: PresenceStore,
) -> std::io::Result<RunningGateway> {
    let bind_addr = format!("{}:{}", cfg.host, cfg.port);
    let listener = TcpListener::bind(&bind_addr)?;
    let addr = listener.local_addr()?;

    let shutdown = Arc::new(AtomicBool::new(false));
    let shutdown_clone = Arc::clone(&shutdown);
    let cron_path = cfg.state_dir.join("cron-jobs.json");
    let shared = SharedGateway {
        admission: AdmissionCoordinator::new(cfg.max_inflight, cfg.max_per_owner, 512),
        metrics: GatewayMetrics::new(),
        presence,
        previews: ActionPreviewStore::new(),
        connectors: ConnectorHub::new(2048, 32, Duration::from_secs(600)),
        memory: SessionMemoryStore::new(24, 512),
        scheduler: CronScheduler::new(Some(cron_path)),
        csrf_token: generate_csrf_nonce(),
        cfg,
        req_seq: Arc::new(AtomicU64::new(1)),
    };

    let handle = thread::spawn(move || {
        for incoming in listener.incoming() {
            if shutdown_clone.load(Ordering::SeqCst) {
                break;
            }
            if let Ok(stream) = incoming {
                let gw = shared.clone();
                let stop = Arc::clone(&shutdown_clone);
                thread::spawn(move || {
                    let _ = handle_connection(stream, &gw, &stop);
                });
            }
        }
    });

    Ok(RunningGateway {
        addr,
        shutdown,
        handle: Some(handle),
    })
}

fn static_asset(path: &str) -> Option<(&'static str, &'static str)> {
    match path {
        "/" | "/index.html" | "/presence" | "/presence/" => {
            Some(("index.html", "text/html; charset=utf-8"))
        }
        "/styles.css" | "/presence/styles.css" => Some(("styles.css", "text/css; charset=utf-8")),
        "/app.js" | "/presence/app.js" => Some(("app.js", "application/javascript; charset=utf-8")),
        "/state.js" | "/presence/state.js" => {
            Some(("state.js", "application/javascript; charset=utf-8"))
        }
        "/contract_adapter.js" | "/presence/contract_adapter.js" => Some((
            "contract_adapter.js",
            "application/javascript; charset=utf-8",
        )),
        "/orb_renderer.js" | "/presence/orb_renderer.js" => {
            Some(("orb_renderer.js", "application/javascript; charset=utf-8"))
        }
        "/audio_capture.js" | "/presence/audio_capture.js" => {
            Some(("audio_capture.js", "application/javascript; charset=utf-8"))
        }
        _ => None,
    }
}

fn handle_connection(
    stream: TcpStream,
    gw: &SharedGateway,
    shutdown: &AtomicBool,
) -> std::io::Result<()> {
    let started = Instant::now();
    stream.set_read_timeout(Some(Duration::from_secs(10)))?;
    stream.set_write_timeout(Some(Duration::from_secs(10)))?;

    let mut writer = stream.try_clone()?;
    let mut reader = BufReader::new(stream);

    let mut request_line = String::new();
    if reader.read_line(&mut request_line)? == 0 {
        return Ok(());
    }
    let parts: Vec<&str> = request_line.split_whitespace().collect();
    if parts.len() < 2 {
        return write_json(
            &mut writer,
            400,
            &JsonValue::object([("detail", JsonValue::from("Malformed HTTP request"))]),
        );
    }
    let method = parts[0];
    let raw_target = parts[1];
    let route = raw_target.split('?').next().unwrap_or(raw_target);

    let mut headers = HashMap::new();
    let mut content_length: usize = 0;
    loop {
        let mut line = String::new();
        let n = reader.read_line(&mut line)?;
        if n == 0 || line == "\r\n" || line == "\n" {
            break;
        }
        if let Some((k, v)) = line.split_once(':') {
            let key = k.trim().to_ascii_lowercase();
            let val = v.trim().to_string();
            if key == "content-length" {
                content_length = val.parse::<usize>().unwrap_or(usize::MAX);
            }
            headers.insert(key, val);
        }
    }

    // Handle RFC-6455 WebSocket upgrade on GET /ws/chat with origin + token parity
    if method == "GET" && route == "/ws/chat" {
        let extra_origins = std::env::var("CURIE_ALLOWED_ORIGINS").ok();
        if !is_allowed_ws_origin(
            headers.get("origin").map(String::as_str),
            extra_origins.as_deref(),
        ) {
            gw.metrics.record_auth_failure();
            return write_json(
                &mut writer,
                403,
                &JsonValue::object([("detail", JsonValue::from("Origin not allowed"))]),
            );
        }
        if !authorize_ws_upgrade(gw.cfg.api_auth_token.as_deref(), raw_target, &headers) {
            gw.metrics.record_auth_failure();
            return write_json(
                &mut writer,
                401,
                &JsonValue::object([("detail", JsonValue::from("Unauthorized"))]),
            );
        }
        let Some(ws_key) = headers.get("sec-websocket-key").cloned() else {
            return write_json(
                &mut writer,
                400,
                &JsonValue::object([(
                    "detail",
                    JsonValue::from("Missing Sec-WebSocket-Key header"),
                )]),
            );
        };
        let seq = gw.req_seq.fetch_add(1, Ordering::Relaxed);
        let session_id = format!("ws-rust-{seq:08x}");
        return handle_ws_chat_session(
            &mut reader,
            &mut writer,
            &ws_key,
            session_id,
            gw.cfg.upstream.as_ref(),
        );
    }

    let is_companion_bff_route = gw.cfg.companion_bff.is_some()
        && (route == "/api/presence/csrf" || route.starts_with("/companion/v1/"));
    let is_static_hud = method == "GET" && static_asset(route).is_some();

    // Constant-time auth gate matching connectors/api.py.
    // Loopback Companion v1 BFF routes enforce CSRF + same-origin instead of browser-held API tokens.
    if !is_companion_bff_route
        && !is_static_hud
        && !authorize_request(gw.cfg.api_auth_token.as_deref(), method, route, &headers)
    {
        gw.metrics.record_auth_failure();
        let res = write_json(
            &mut writer,
            401,
            &JsonValue::object([("detail", JsonValue::from("Unauthorized"))]),
        );
        gw.metrics
            .record_request(started.elapsed().as_micros() as u64);
        return res;
    }

    let result = match method {
        "GET" => handle_get(route, raw_target, gw, &mut writer, shutdown),
        "POST" => {
            let max_allowed = if matches!(route, "/transcribe" | "/analyze-attachment") {
                MAX_MULTIPART_BODY_BYTES
            } else {
                MAX_BODY_BYTES
            };
            if content_length > max_allowed {
                write_json(
                    &mut writer,
                    413,
                    &JsonValue::object([(
                        "detail",
                        JsonValue::from("Request body exceeds size limit"),
                    )]),
                )
            } else {
                let mut body = vec![0u8; content_length];
                if content_length > 0 {
                    reader.read_exact(&mut body)?;
                }
                handle_post(route, &headers, &body, gw, &mut writer)
            }
        }
        "DELETE" => handle_delete(route, &headers, gw, &mut writer),
        _ => write_json(
            &mut writer,
            405,
            &JsonValue::object([("detail", JsonValue::from("Method not allowed"))]),
        ),
    };

    gw.metrics
        .record_request(started.elapsed().as_micros() as u64);
    result
}

fn handle_get(
    route: &str,
    raw_target: &str,
    gw: &SharedGateway,
    writer: &mut TcpStream,
    shutdown: &AtomicBool,
) -> std::io::Result<()> {
    if route == "/health" {
        let payload = JsonValue::object([
            ("status", JsonValue::from("ok")),
            ("runtime", JsonValue::from("rust-curie-gateway")),
            ("timestamp", JsonValue::from(now_iso_utc())),
            (
                "workflow_initialized",
                JsonValue::from(gw.cfg.upstream.is_some() || gw.cfg.direct_llm.is_some()),
            ),
            (
                "upstream_configured",
                JsonValue::from(gw.cfg.upstream.is_some()),
            ),
            (
                "direct_llm_configured",
                JsonValue::from(gw.cfg.direct_llm.is_some()),
            ),
            (
                "uptime_seconds",
                JsonValue::from(gw.metrics.uptime_seconds() as i64),
            ),
            ("admission", gw.admission.snapshot_json()),
        ]);
        return write_json(writer, 200, &payload);
    }

    if route == "/metrics" {
        let payload = JsonValue::object([
            ("runtime", JsonValue::from("rust-curie-gateway")),
            ("metrics", gw.metrics.snapshot_json()),
            ("admission", gw.admission.snapshot_json()),
        ]);
        return write_json(writer, 200, &payload);
    }

    if route == "/api/gateway/connectors/status" {
        return write_json(writer, 200, &gw.connectors.status_json());
    }

    if route == "/api/gateway/cron/list" {
        return write_json(writer, 200, &gw.scheduler.list_json());
    }

    if route == "/api/gateway/vault/status" {
        let owner_id =
            extract_query_param(raw_target, "owner_id").unwrap_or_else(|| "default".to_string());
        let key = std::env::var("CURIE_CREDENTIAL_KEY").ok();
        let store_path = default_vault_store_path();
        let status = vault_status_for_owner(&owner_id, &store_path, key.as_deref());
        return write_json(writer, 200, &status);
    }

    if route == "/api/gateway/infisical/status" {
        let cfg_path = std::env::var("CURIE_INFISICAL_CONFIG")
            .ok()
            .map(PathBuf::from)
            .filter(|p| !p.as_os_str().is_empty());
        let payload = match cfg_path {
            Some(path) => match InfisicalClient::from_file(&path) {
                Ok(client) => client.status_json(),
                Err(err) => JsonValue::object([
                    ("backend", JsonValue::from("infisical_rust")),
                    ("configured", JsonValue::from(false)),
                    ("error", JsonValue::from(err.reason)),
                    ("plaintextFilesForbidden", JsonValue::from(true)),
                ]),
            },
            None => JsonValue::object([
                ("backend", JsonValue::from("infisical_rust")),
                ("configured", JsonValue::from(false)),
                ("plaintextFilesForbidden", JsonValue::from(true)),
            ]),
        };
        return write_json(writer, 200, &payload);
    }

    if route == "/api/gateway/llm/status" {
        let payload = match &gw.cfg.direct_llm {
            Some(llm) => llm.status_json(),
            None => JsonValue::object([
                ("runtime", JsonValue::from("rust-direct-llm")),
                ("configured", JsonValue::from(false)),
            ]),
        };
        return write_json(writer, 200, &payload);
    }

    if route == "/capabilities" {
        if let Some(upstream) = &gw.cfg.upstream {
            match upstream.forward_json("GET", "/capabilities", None, Duration::from_secs(5)) {
                Ok(resp) => {
                    return write_bytes(
                        writer,
                        resp.status,
                        "application/json; charset=utf-8",
                        &resp.body,
                    );
                }
                Err(_) => gw.metrics.record_upstream_error(),
            }
        }
        let payload = JsonValue::object([
            ("runtime", JsonValue::from("rust-curie-gateway")),
            (
                "upstream_connected",
                JsonValue::from(gw.cfg.upstream.is_some()),
            ),
            (
                "capabilities",
                JsonValue::Array(vec![
                    JsonValue::from("chat_admission"),
                    JsonValue::from("idempotency_replay"),
                    JsonValue::from("sse_streaming"),
                    JsonValue::from("websocket_chat"),
                    JsonValue::from("privacy_router"),
                    JsonValue::from("action_previews"),
                    JsonValue::from("connector_ingress_queue"),
                    JsonValue::from("direct_rust_llm"),
                    JsonValue::from("turn_kernel_classifier"),
                    JsonValue::from("isolated_session_memory"),
                    JsonValue::from("bounded_tool_sandbox"),
                    JsonValue::from("cron_scheduler"),
                    JsonValue::from("outbound_delivery_backoff"),
                    JsonValue::from("fernet_vault_reader"),
                    JsonValue::from("presence_hud"),
                ]),
            ),
        ]);
        return write_json(writer, 200, &payload);
    }

    if route == "/api/presence/csrf" {
        return write_json(
            writer,
            200,
            &JsonValue::object([
                ("csrf_token", JsonValue::from(gw.csrf_token.as_str())),
                (
                    "companion_v1_configured",
                    JsonValue::from(gw.cfg.companion_bff.is_some()),
                ),
            ]),
        );
    }

    if route == "/companion/v1/events" {
        return match &gw.cfg.companion_bff {
            Some(bff) => match bff.stream_events(writer) {
                Ok(()) => Ok(()),
                Err(msg) => write_json(
                    writer,
                    502,
                    &JsonValue::object([("detail", JsonValue::from(msg))]),
                ),
            },
            None => write_json(
                writer,
                503,
                &JsonValue::object([(
                    "detail",
                    JsonValue::from("Companion v1 BFF not configured (pass --companion-url)"),
                )]),
            ),
        };
    }

    if matches!(
        route,
        "/companion/v1/status" | "/companion/v1/pilot/pending"
    ) {
        let sub_path = route.strip_prefix("/companion/v1").unwrap_or(route);
        return proxy_companion_v1_json(
            gw.cfg.companion_bff.as_ref(),
            "GET",
            sub_path,
            None,
            writer,
        );
    }

    if route == "/api/presence/state" {
        return write_json(writer, 200, &gw.presence.snapshot_json());
    }

    if route == "/api/presence/events" {
        return handle_presence_sse(&gw.presence, writer, shutdown);
    }

    if let Some((filename, content_type)) = static_asset(route) {
        let canonical_dir = fs::canonicalize(&gw.cfg.web_dir)?;
        let candidate = fs::canonicalize(gw.cfg.web_dir.join(filename));
        match candidate {
            Ok(path) if path.starts_with(&canonical_dir) && path.is_file() => {
                let bytes = fs::read(path)?;
                return write_bytes(writer, 200, content_type, &bytes);
            }
            _ => {
                return write_json(
                    writer,
                    404,
                    &JsonValue::object([("detail", JsonValue::from("Asset not found"))]),
                );
            }
        }
    }

    write_json(
        writer,
        404,
        &JsonValue::object([("detail", JsonValue::from("Not found"))]),
    )
}

fn handle_presence_sse(
    store: &PresenceStore,
    writer: &mut TcpStream,
    shutdown: &AtomicBool,
) -> std::io::Result<()> {
    let header = "HTTP/1.1 200 OK\r\n\
Content-Type: text/event-stream\r\n\
Cache-Control: no-store\r\n\
Connection: keep-alive\r\n\
X-Content-Type-Options: nosniff\r\n\r\n";
    writer.write_all(header.as_bytes())?;
    let initial = JsonValue::object([
        ("type", JsonValue::from("snapshot")),
        ("data", store.snapshot_json()),
    ])
    .to_json_string();
    writer.write_all(format!("data: {initial}\n\n").as_bytes())?;
    writer.flush()?;

    let rx = store.subscribe();
    while !shutdown.load(Ordering::SeqCst) {
        match rx.recv_timeout(Duration::from_secs(1)) {
            Ok(frame) => {
                if writer
                    .write_all(format!("data: {frame}\n\n").as_bytes())
                    .is_err()
                    || writer.flush().is_err()
                {
                    break;
                }
            }
            Err(std::sync::mpsc::RecvTimeoutError::Timeout) => {
                if writer.write_all(b": keepalive\n\n").is_err() || writer.flush().is_err() {
                    break;
                }
            }
            Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => break,
        }
    }
    Ok(())
}

fn handle_post(
    route: &str,
    headers: &HashMap<String, String>,
    body_bytes: &[u8],
    gw: &SharedGateway,
    writer: &mut TcpStream,
) -> std::io::Result<()> {
    // Binary-safe multipart forwarding for /transcribe & /analyze-attachment (Phase 1 parity)
    if matches!(route, "/transcribe" | "/analyze-attachment") {
        let Some(upstream) = &gw.cfg.upstream else {
            return write_json(
                writer,
                503,
                &JsonValue::object([(
                    "detail",
                    JsonValue::from("No upstream configured for multipart media endpoints"),
                )]),
            );
        };
        let ct = headers.get("content-type").map(String::as_str);
        return match upstream.forward_raw("POST", route, ct, body_bytes, Duration::from_secs(60)) {
            Ok(resp) => write_bytes(
                writer,
                resp.status,
                "application/json; charset=utf-8",
                &resp.body,
            ),
            Err(err) => {
                gw.metrics.record_upstream_error();
                write_json(
                    writer,
                    502,
                    &JsonValue::object([("detail", JsonValue::from(err))]),
                )
            }
        };
    }

    // Companion v1 loopback BFF mutations (CSRF + Origin enforced, server-side tokens injected)
    if matches!(
        route,
        "/companion/v1/presence"
            | "/companion/v1/pilot/plans"
            | "/companion/v1/pilot/decide"
            | "/companion/v1/pilot/next"
            | "/companion/v1/pilot/result"
            | "/companion/v1/pilot/stop"
            | "/companion/v1/pilot/reset"
            | "/companion/v1/casual/preview"
            | "/companion/v1/casual"
            | "/companion/v1/casual/stop"
    ) {
        if let Err(err) = validate_browser_csrf(&gw.csrf_token, headers) {
            return write_json(
                writer,
                403,
                &JsonValue::object([("detail", JsonValue::from(err))]),
            );
        }
        let sub_path = route.strip_prefix("/companion/v1").unwrap_or(route);
        return proxy_companion_v1_json(
            gw.cfg.companion_bff.as_ref(),
            "POST",
            sub_path,
            Some(body_bytes),
            writer,
        );
    }

    // Signed platform webhook ingress (Phase 2 Rust connector gateway)
    if matches!(
        route,
        "/line/webhook" | "/slack/webhook" | "/telegram/webhook" | "/whatsapp/webhook"
    ) {
        return handle_signed_webhook(route, headers, body_bytes, gw, writer);
    }

    let body = if body_bytes.is_empty() {
        JsonValue::object(std::iter::empty::<(&str, JsonValue)>())
    } else {
        let Ok(text) = std::str::from_utf8(body_bytes) else {
            return write_json(
                writer,
                400,
                &JsonValue::object([("detail", JsonValue::from("Invalid UTF-8 body"))]),
            );
        };
        match parse_json(text) {
            Ok(v) if v.as_object().is_some() => v,
            Ok(_) => {
                return write_json(
                    writer,
                    400,
                    &JsonValue::object([(
                        "detail",
                        JsonValue::from("JSON body must be an object"),
                    )]),
                );
            }
            Err(err) => {
                return write_json(
                    writer,
                    400,
                    &JsonValue::object([("detail", JsonValue::from(err.message))]),
                );
            }
        }
    };

    // Route embedded Presence HUD endpoints
    if route.starts_with("/api/presence/") {
        return handle_presence_post(route, &body, &gw.presence, writer);
    }

    // Phase 3A Immutable Action Preview endpoints
    if route == "/api/gateway/previews" {
        return handle_preview_create(&body, &gw.previews, writer);
    }
    if route == "/api/gateway/previews/consume" {
        return handle_preview_consume(&body, &gw.previews, writer);
    }

    // Phase 3D Bounded Multi-Step Tool-Planning Turn Loop
    if route == "/api/gateway/agent/turn" {
        return handle_agent_turn(&body, gw, writer);
    }

    // Phase 4C Privacy-Gated Opt-In Free Cloud Fast Lane Turn
    if route == "/api/gateway/fast-lane/turn" {
        return handle_fast_lane_turn(&body, gw, writer);
    }

    // Phase 2 Connector Ingress, Pop & Outbound Backoff Delivery endpoints
    if route == "/api/gateway/connectors/ingest" {
        return handle_connector_ingest(&body, &gw.connectors, writer);
    }
    if route == "/api/gateway/connectors/pop" {
        return handle_connector_pop(&body, &gw.connectors, writer);
    }
    if route == "/api/gateway/connectors/outbound/enqueue" {
        return handle_outbound_enqueue(&body, &gw.connectors, writer);
    }
    if route == "/api/gateway/connectors/outbound/dispatch" {
        return handle_outbound_dispatch(&body, &gw.connectors, writer);
    }
    if route == "/api/gateway/connectors/outbound/pop" {
        let now = body
            .get("now_unix")
            .and_then(JsonValue::as_f64)
            .map(|n| n as i64)
            .unwrap_or_else(unix_now_secs);
        return match gw.connectors.pop_due_outbound(now) {
            Some(job) => write_json(
                writer,
                200,
                &JsonValue::object([("found", JsonValue::from(true)), ("job", job.to_json())]),
            ),
            None => write_json(
                writer,
                200,
                &JsonValue::object([("found", JsonValue::from(false))]),
            ),
        };
    }
    if route == "/api/gateway/connectors/outbound/ack" {
        let id = body
            .get("delivery_id")
            .and_then(JsonValue::as_str)
            .unwrap_or("");
        return write_json(
            writer,
            200,
            &JsonValue::object([("acked", JsonValue::from(gw.connectors.ack_outbound(id)))]),
        );
    }
    if route == "/api/gateway/connectors/outbound/fail" {
        let id = body
            .get("delivery_id")
            .and_then(JsonValue::as_str)
            .unwrap_or("");
        let err = body
            .get("error")
            .and_then(JsonValue::as_str)
            .unwrap_or("delivery_failed");
        let now = body
            .get("now_unix")
            .and_then(JsonValue::as_f64)
            .map(|n| n as i64)
            .unwrap_or_else(unix_now_secs);
        return match gw.connectors.fail_outbound(id, err, now) {
            Some((outcome, job)) => write_json(
                writer,
                200,
                &JsonValue::object([
                    ("outcome", JsonValue::from(outcome)),
                    ("job", job.to_json()),
                ]),
            ),
            None => write_json(
                writer,
                404,
                &JsonValue::object([(
                    "detail",
                    JsonValue::from("Outbound delivery not in flight"),
                )]),
            ),
        };
    }

    // Phase 4B Bounded Tool Sandbox & Cron Scheduler endpoints
    if route == "/api/gateway/tools/exec" {
        return handle_sandbox_exec(&body, &gw.cfg.workspace_root, writer);
    }
    if route == "/api/gateway/cron/add" {
        let owner = body
            .get("owner_id")
            .and_then(JsonValue::as_str)
            .unwrap_or("");
        let sched = body
            .get("schedule")
            .and_then(JsonValue::as_str)
            .unwrap_or("");
        let prompt = body.get("prompt").and_then(JsonValue::as_str).unwrap_or("");
        let enabled = body
            .get("enabled")
            .and_then(JsonValue::as_bool)
            .unwrap_or(true);
        return match gw.scheduler.add_job(owner, sched, prompt, enabled) {
            Ok(job) => write_json(writer, 200, &job.to_json()),
            Err(err) => write_json(
                writer,
                400,
                &JsonValue::object([("detail", JsonValue::from(err))]),
            ),
        };
    }
    if route == "/api/gateway/cron/toggle" {
        let id = body.get("id").and_then(JsonValue::as_str).unwrap_or("");
        let enabled = body
            .get("enabled")
            .and_then(JsonValue::as_bool)
            .unwrap_or(false);
        return match gw.scheduler.set_enabled(id, enabled) {
            Ok(job) => write_json(writer, 200, &job.to_json()),
            Err(err) => write_json(
                writer,
                404,
                &JsonValue::object([("detail", JsonValue::from(err))]),
            ),
        };
    }
    if route == "/api/gateway/cron/remove" {
        let id = body.get("id").and_then(JsonValue::as_str).unwrap_or("");
        return write_json(
            writer,
            200,
            &JsonValue::object([("removed", JsonValue::from(gw.scheduler.remove(id)))]),
        );
    }
    if route == "/api/gateway/cron/due" {
        let now_u64 = body
            .get("unix_secs")
            .and_then(JsonValue::as_f64)
            .map(|n| n.max(0.0) as u64)
            .unwrap_or_else(|| unix_now_secs().max(0) as u64);
        let due = gw
            .scheduler
            .due_jobs(now_u64)
            .iter()
            .map(|j| j.to_json())
            .collect();
        return write_json(
            writer,
            200,
            &JsonValue::object([
                ("unix_secs", JsonValue::from(now_u64 as i64)),
                ("due_jobs", JsonValue::Array(due)),
            ]),
        );
    }

    // Phase 3B Turn Kernel Classifier & Owner-Isolated Session Memory endpoints
    if route == "/api/gateway/kernel/classify" {
        let text = body.get("text").and_then(JsonValue::as_str).unwrap_or("");
        return write_json(writer, 200, &classify_turn(text).to_json());
    }
    if route == "/api/gateway/sessions/list" {
        let owner_id = body
            .get("owner_id")
            .and_then(JsonValue::as_str)
            .map(str::trim)
            .unwrap_or("");
        if owner_id.is_empty() {
            return write_json(
                writer,
                400,
                &JsonValue::object([("detail", JsonValue::from("owner_id is required"))]),
            );
        }
        return write_json(writer, 200, &gw.memory.owner_summary_json(owner_id));
    }
    if route == "/api/gateway/sessions/clear" {
        let owner_id = body
            .get("owner_id")
            .and_then(JsonValue::as_str)
            .map(str::trim)
            .unwrap_or("");
        if owner_id.is_empty() {
            return write_json(
                writer,
                400,
                &JsonValue::object([("detail", JsonValue::from("owner_id is required"))]),
            );
        }
        let cleared = gw.memory.clear_owner(owner_id);
        return write_json(
            writer,
            200,
            &JsonValue::object([
                ("status", JsonValue::from("ok")),
                ("cleared_sessions", JsonValue::from(cleared)),
            ]),
        );
    }

    if route == "/chat" || route == "/chat/stream" {
        return handle_chat_post(route, &body, body_bytes, gw, writer);
    }

    write_json(
        writer,
        404,
        &JsonValue::object([("detail", JsonValue::from("Not found"))]),
    )
}

fn handle_chat_post(
    route: &str,
    body: &JsonValue,
    raw_body: &[u8],
    gw: &SharedGateway,
    writer: &mut TcpStream,
) -> std::io::Result<()> {
    let seq = gw.req_seq.fetch_add(1, Ordering::Relaxed);
    let generated_id = format!("00000000-0000-4000-8000-{seq:012x}");
    let validated = match validate_chat_request(body, &generated_id) {
        Ok(v) => v,
        Err(msg) => {
            return write_json(
                writer,
                400,
                &JsonValue::object([("detail", JsonValue::from(msg))]),
            );
        }
    };

    let want_stream = route == "/chat/stream" || validated.stream;
    if want_stream {
        if let Some(upstream) = &gw.cfg.upstream {
            return match upstream.stream_sse("/chat/stream", raw_body, writer) {
                Ok(()) => Ok(()),
                Err(err) => {
                    gw.metrics.record_upstream_error();
                    write_json(
                        writer,
                        502,
                        &JsonValue::object([("detail", JsonValue::from(err))]),
                    )
                }
            };
        }
        if let Some(llm) = &gw.cfg.direct_llm {
            let history = gw.memory.history(&validated.user_id, "api");
            return match llm.stream_local_to_curie_sse(&validated.message, &history, writer) {
                Ok(reply_text) => {
                    gw.memory
                        .append_turn(&validated.user_id, "api", "user", &validated.message);
                    gw.memory
                        .append_turn(&validated.user_id, "api", "assistant", &reply_text);
                    Ok(())
                }
                Err(err) => {
                    gw.metrics.record_upstream_error();
                    write_json(
                        writer,
                        502,
                        &JsonValue::object([("detail", JsonValue::from(err))]),
                    )
                }
            };
        }
        return write_json(
            writer,
            500,
            &JsonValue::object([("detail", JsonValue::from("System not initialized"))]),
        );
    }

    if gw.cfg.upstream.is_none() && gw.cfg.direct_llm.is_none() {
        return write_json(
            writer,
            500,
            &JsonValue::object([("detail", JsonValue::from("System not initialized"))]),
        );
    }

    let lease_token =
        match gw
            .admission
            .begin(&validated.request_id, &validated.user_id, gw.cfg.lease_ttl)
        {
            AdmissionOutcome::Admitted { lease_token } => lease_token,
            AdmissionOutcome::Replay { response } => return write_json(writer, 200, &response),
            AdmissionOutcome::CrossOwnerForbidden => {
                return write_json(
                    writer,
                    403,
                    &JsonValue::object([(
                        "detail",
                        JsonValue::from("Idempotency key belongs to another user"),
                    )]),
                );
            }
            AdmissionOutcome::InProgress => {
                return write_json(
                    writer,
                    409,
                    &JsonValue::object([(
                        "detail",
                        JsonValue::from("Request is already in progress"),
                    )]),
                );
            }
            AdmissionOutcome::OwnerBusy => {
                return write_json(
                    writer,
                    429,
                    &JsonValue::object([(
                        "detail",
                        JsonValue::from("Too many requests for this user"),
                    )]),
                );
            }
            AdmissionOutcome::Overloaded => {
                return write_json(
                    writer,
                    503,
                    &JsonValue::object([(
                        "detail",
                        JsonValue::from("Curie is handling too many requests"),
                    )]),
                );
            }
        };

    if let Some(upstream) = &gw.cfg.upstream {
        return match upstream.forward_json("POST", "/chat", Some(raw_body), Duration::from_secs(60))
        {
            Ok(resp) if resp.status == 200 => {
                if let Some(parsed) = LoopbackUpstream::parse_json_response(&resp) {
                    let _ = gw.admission.finish(
                        &validated.request_id,
                        lease_token,
                        parsed.clone(),
                        gw.cfg.replay_ttl,
                    );
                    write_json(writer, 200, &parsed)
                } else {
                    gw.admission.fail(&validated.request_id, lease_token);
                    gw.metrics.record_upstream_error();
                    write_json(
                        writer,
                        502,
                        &JsonValue::object([(
                            "detail",
                            JsonValue::from("Upstream returned invalid JSON"),
                        )]),
                    )
                }
            }
            Ok(resp) => {
                gw.admission.fail(&validated.request_id, lease_token);
                write_bytes(
                    writer,
                    resp.status,
                    "application/json; charset=utf-8",
                    &resp.body,
                )
            }
            Err(err) => {
                gw.admission.fail(&validated.request_id, lease_token);
                gw.metrics.record_upstream_error();
                write_json(
                    writer,
                    502,
                    &JsonValue::object([("detail", JsonValue::from(err))]),
                )
            }
        };
    }

    if let Some(llm) = &gw.cfg.direct_llm {
        let history = gw.memory.history(&validated.user_id, "api");
        let classification = classify_turn(&validated.message);
        return match llm.complete_local(&validated.message, &history) {
            Ok(reply) => {
                gw.memory
                    .append_turn(&validated.user_id, "api", "user", &validated.message);
                gw.memory
                    .append_turn(&validated.user_id, "api", "assistant", &reply.text);
                let response = JsonValue::object([
                    ("text", JsonValue::from(reply.text)),
                    ("timestamp", JsonValue::from(now_iso_utc())),
                    ("model_used", JsonValue::from(reply.model_used)),
                    (
                        "processing_time_ms",
                        JsonValue::from(reply.processing_time_ms),
                    ),
                    ("voice_url", JsonValue::Null),
                    ("route", JsonValue::from(reply.route)),
                    ("provider", JsonValue::from(reply.provider)),
                    ("intent", JsonValue::from(classification.intent)),
                ]);
                let _ = gw.admission.finish(
                    &validated.request_id,
                    lease_token,
                    response.clone(),
                    gw.cfg.replay_ttl,
                );
                write_json(writer, 200, &response)
            }
            Err(err) => {
                gw.admission.fail(&validated.request_id, lease_token);
                gw.metrics.record_upstream_error();
                write_json(
                    writer,
                    502,
                    &JsonValue::object([("detail", JsonValue::from(err))]),
                )
            }
        };
    }

    gw.admission.fail(&validated.request_id, lease_token);
    write_json(
        writer,
        500,
        &JsonValue::object([("detail", JsonValue::from("System not initialized"))]),
    )
}

fn handle_presence_post(
    route: &str,
    body: &JsonValue,
    store: &PresenceStore,
    writer: &mut TcpStream,
) -> std::io::Result<()> {
    if contains_forbidden_secret_field(body) {
        return write_json(
            writer,
            400,
            &JsonValue::object([(
                "detail",
                JsonValue::from(
                    "Plaintext API keys are forbidden; configure secrets only through Curie's vault.",
                ),
            )]),
        );
    }

    match route {
        "/api/presence/state/transition" => match store.transition_presence(body) {
            Ok(v) => write_json(writer, 200, &v),
            Err(e) => write_json(
                writer,
                e.status_code(),
                &JsonValue::object([("detail", JsonValue::from(e.message()))]),
            ),
        },
        "/api/presence/wake/config" => match store.update_wake_config(body) {
            Ok(v) => write_json(writer, 200, &v),
            Err(e) => write_json(
                writer,
                e.status_code(),
                &JsonValue::object([("detail", JsonValue::from(e.message()))]),
            ),
        },
        "/api/presence/wake/enroll" => match store.record_wake_enrollment(body) {
            Ok(v) => write_json(writer, 200, &v),
            Err(e) => write_json(
                writer,
                e.status_code(),
                &JsonValue::object([("detail", JsonValue::from(e.message()))]),
            ),
        },
        "/api/presence/wake/reset" => write_json(writer, 200, &store.reset_wake_voiceprint()),
        "/api/presence/wake/verify" => write_json(writer, 200, &store.verify_wake_speaker(body)),
        "/api/presence/pilot/config" => write_json(writer, 200, &store.update_pilot_config(body)),
        "/api/presence/pilot/approve" => match store.decide_pilot_plan(body, true) {
            Ok(v) => write_json(writer, 200, &v),
            Err(e) => write_json(
                writer,
                e.status_code(),
                &JsonValue::object([("detail", JsonValue::from(e.message()))]),
            ),
        },
        "/api/presence/pilot/deny" => match store.decide_pilot_plan(body, false) {
            Ok(v) => write_json(writer, 200, &v),
            Err(e) => write_json(
                writer,
                e.status_code(),
                &JsonValue::object([("detail", JsonValue::from(e.message()))]),
            ),
        },
        "/api/presence/pilot/emergency-stop" => {
            write_json(writer, 200, &store.set_pilot_emergency_stop(body))
        }
        "/api/presence/pilot/check-input" => {
            let text = body.get("text").and_then(JsonValue::as_str).unwrap_or("");
            let role = body
                .get("targetRole")
                .and_then(JsonValue::as_str)
                .unwrap_or("");
            let label = body
                .get("targetLabel")
                .and_then(JsonValue::as_str)
                .unwrap_or("");
            let verdict = inspect_pilot_sensitive_input(text, role, label);
            write_json(
                writer,
                200,
                &JsonValue::object([
                    ("refused", JsonValue::from(verdict.refused)),
                    ("reason", JsonValue::from(verdict.reason)),
                    ("message", JsonValue::from(verdict.message)),
                ]),
            )
        }
        "/api/presence/cloud/config" => match store.update_cloud_config(body) {
            Ok(v) => write_json(writer, 200, &v),
            Err(e) => write_json(
                writer,
                e.status_code(),
                &JsonValue::object([("detail", JsonValue::from(e.message()))]),
            ),
        },
        "/api/presence/cloud/kill-switch" => {
            let active = body
                .get("active")
                .and_then(JsonValue::as_bool)
                .unwrap_or(true);
            let ks_payload = JsonValue::object([("kill_switch", JsonValue::from(active))]);
            match store.update_cloud_config(&ks_payload) {
                Ok(v) => write_json(writer, 200, &v),
                Err(e) => write_json(
                    writer,
                    e.status_code(),
                    &JsonValue::object([("detail", JsonValue::from(e.message()))]),
                ),
            }
        }
        "/api/presence/cloud/route-preview" => {
            let prompt = body.get("prompt").and_then(JsonValue::as_str).unwrap_or("");
            let empty_ctx = JsonValue::object(std::iter::empty::<(&str, JsonValue)>());
            let ctx = body.get("context_flags").unwrap_or(&empty_ctx);
            let snap = store.snapshot_json();
            let empty_cloud = JsonValue::object(std::iter::empty::<(&str, JsonValue)>());
            let cloud = snap.get("cloud").unwrap_or(&empty_cloud);
            let decision = evaluate_privacy_route(prompt, ctx, cloud);
            write_json(writer, 200, &decision.to_json())
        }
        _ => write_json(
            writer,
            404,
            &JsonValue::object([("detail", JsonValue::from("Unknown presence endpoint"))]),
        ),
    }
}

fn handle_signed_webhook(
    route: &str,
    headers: &HashMap<String, String>,
    raw_body: &[u8],
    gw: &SharedGateway,
    writer: &mut TcpStream,
) -> std::io::Result<()> {
    let verified = match route {
        "/line/webhook" => {
            let secret = std::env::var("LINE_CHANNEL_SECRET").unwrap_or_default();
            let sig = headers
                .get("x-line-signature")
                .map(String::as_str)
                .unwrap_or("");
            !secret.is_empty() && verify_line_signature(&secret, sig, raw_body)
        }
        "/slack/webhook" => {
            let secret = std::env::var("SLACK_SIGNING_SECRET").unwrap_or_default();
            let ts = headers
                .get("x-slack-request-timestamp")
                .map(String::as_str)
                .unwrap_or("");
            let sig = headers
                .get("x-slack-signature")
                .map(String::as_str)
                .unwrap_or("");
            !secret.is_empty()
                && verify_slack_signature(&secret, ts, sig, raw_body, unix_now_secs())
        }
        "/telegram/webhook" => {
            let secret = std::env::var("TELEGRAM_WEBHOOK_SECRET").unwrap_or_default();
            let sig = headers
                .get("x-telegram-bot-api-secret-token")
                .map(String::as_str)
                .unwrap_or("");
            verify_telegram_secret(&secret, sig)
        }
        "/whatsapp/webhook" => {
            let secret = std::env::var("WHATSAPP_APP_SECRET").unwrap_or_default();
            let sig = headers
                .get("x-hub-signature-256")
                .map(String::as_str)
                .unwrap_or("");
            !secret.is_empty() && verify_meta_signature(&secret, sig, raw_body)
        }
        _ => false,
    };

    if !verified {
        gw.connectors.record_signature_failure();
        return write_json(
            writer,
            401,
            &JsonValue::object([("detail", JsonValue::from("Invalid webhook signature"))]),
        );
    }

    let channel = route
        .trim_start_matches('/')
        .split('/')
        .next()
        .unwrap_or("webhook");
    let parsed = std::str::from_utf8(raw_body)
        .ok()
        .and_then(|s| parse_json(s).ok())
        .unwrap_or_else(|| JsonValue::object(std::iter::empty::<(&str, JsonValue)>()));
    let seq = gw.req_seq.fetch_add(1, Ordering::Relaxed);
    let msg_id = parsed
        .get("message_id")
        .and_then(JsonValue::as_str)
        .map(ToString::to_string)
        .unwrap_or_else(|| format!("{channel}-{seq}"));
    let conv_id = parsed
        .get("conversation_id")
        .and_then(JsonValue::as_str)
        .unwrap_or("default")
        .to_string();
    let user_id = parsed
        .get("user_id")
        .and_then(JsonValue::as_str)
        .unwrap_or("webhook-user")
        .to_string();
    let text = parsed
        .get("text")
        .and_then(JsonValue::as_str)
        .unwrap_or("")
        .to_string();

    match gw.connectors.ingest(InboundEnvelope {
        channel: channel.to_string(),
        conversation_id: conv_id,
        message_id: msg_id,
        user_id,
        text,
        received_at: now_iso_utc(),
    }) {
        IngestOutcome::Enqueued { queue_depth } => write_json(
            writer,
            200,
            &JsonValue::object([
                ("status", JsonValue::from("enqueued")),
                ("channel", JsonValue::from(channel)),
                ("queue_depth", JsonValue::from(queue_depth)),
            ]),
        ),
        IngestOutcome::Duplicate => write_json(
            writer,
            200,
            &JsonValue::object([
                ("status", JsonValue::from("duplicate_ignored")),
                ("channel", JsonValue::from(channel)),
            ]),
        ),
        IngestOutcome::QueueFull => write_json(
            writer,
            429,
            &JsonValue::object([("detail", JsonValue::from("Connector queue is full"))]),
        ),
    }
}

fn handle_connector_ingest(
    body: &JsonValue,
    hub: &ConnectorHub,
    writer: &mut TcpStream,
) -> std::io::Result<()> {
    let channel = body
        .get("channel")
        .and_then(JsonValue::as_str)
        .map(str::trim)
        .unwrap_or("");
    let conversation_id = body
        .get("conversation_id")
        .and_then(JsonValue::as_str)
        .map(str::trim)
        .unwrap_or("");
    let message_id = body
        .get("message_id")
        .and_then(JsonValue::as_str)
        .map(str::trim)
        .unwrap_or("");
    let user_id = body
        .get("user_id")
        .and_then(JsonValue::as_str)
        .map(str::trim)
        .unwrap_or("");
    let text = body.get("text").and_then(JsonValue::as_str).unwrap_or("");
    if channel.is_empty() || conversation_id.is_empty() || message_id.is_empty() {
        return write_json(
            writer,
            400,
            &JsonValue::object([(
                "detail",
                JsonValue::from("channel, conversation_id, and message_id are required"),
            )]),
        );
    }
    match hub.ingest(InboundEnvelope {
        channel: channel.to_string(),
        conversation_id: conversation_id.to_string(),
        message_id: message_id.to_string(),
        user_id: user_id.to_string(),
        text: text.to_string(),
        received_at: now_iso_utc(),
    }) {
        IngestOutcome::Enqueued { queue_depth } => write_json(
            writer,
            200,
            &JsonValue::object([
                ("status", JsonValue::from("enqueued")),
                ("queue_depth", JsonValue::from(queue_depth)),
            ]),
        ),
        IngestOutcome::Duplicate => write_json(
            writer,
            200,
            &JsonValue::object([("status", JsonValue::from("duplicate_ignored"))]),
        ),
        IngestOutcome::QueueFull => write_json(
            writer,
            429,
            &JsonValue::object([("detail", JsonValue::from("Connector queue is full"))]),
        ),
    }
}

fn handle_connector_pop(
    body: &JsonValue,
    hub: &ConnectorHub,
    writer: &mut TcpStream,
) -> std::io::Result<()> {
    let channel = body
        .get("channel")
        .and_then(JsonValue::as_str)
        .map(str::trim)
        .unwrap_or("");
    let conversation_id = body
        .get("conversation_id")
        .and_then(JsonValue::as_str)
        .map(str::trim)
        .unwrap_or("");
    if channel.is_empty() || conversation_id.is_empty() {
        return write_json(
            writer,
            400,
            &JsonValue::object([(
                "detail",
                JsonValue::from("channel and conversation_id are required"),
            )]),
        );
    }
    match hub.pop_next(channel, conversation_id) {
        Some(env) => write_json(
            writer,
            200,
            &JsonValue::object([
                ("found", JsonValue::from(true)),
                ("channel", JsonValue::from(env.channel)),
                ("conversation_id", JsonValue::from(env.conversation_id)),
                ("message_id", JsonValue::from(env.message_id)),
                ("user_id", JsonValue::from(env.user_id)),
                ("text", JsonValue::from(env.text)),
                ("received_at", JsonValue::from(env.received_at)),
            ]),
        ),
        None => write_json(
            writer,
            200,
            &JsonValue::object([("found", JsonValue::from(false))]),
        ),
    }
}

fn handle_outbound_enqueue(
    body: &JsonValue,
    hub: &ConnectorHub,
    writer: &mut TcpStream,
) -> std::io::Result<()> {
    let channel = body
        .get("channel")
        .and_then(JsonValue::as_str)
        .map(str::trim)
        .unwrap_or("");
    let dest = body
        .get("destination")
        .and_then(JsonValue::as_str)
        .map(str::trim)
        .unwrap_or("");
    let text = body.get("text").and_then(JsonValue::as_str).unwrap_or("");
    if channel.is_empty() || dest.is_empty() || text.is_empty() {
        return write_json(
            writer,
            400,
            &JsonValue::object([(
                "detail",
                JsonValue::from("channel, destination, and text are required"),
            )]),
        );
    }
    let max_attempts = body
        .get("max_attempts")
        .and_then(JsonValue::as_f64)
        .map(|n| n as u32)
        .unwrap_or(3);
    let now = body
        .get("now_unix")
        .and_then(JsonValue::as_f64)
        .map(|n| n as i64)
        .unwrap_or_else(unix_now_secs);
    match hub.enqueue_outbound(channel, dest, text, max_attempts, now) {
        Ok(job) => write_json(writer, 200, &job.to_json()),
        Err(err) => write_json(
            writer,
            429,
            &JsonValue::object([("detail", JsonValue::from(err))]),
        ),
    }
}

fn handle_sandbox_exec(
    body: &JsonValue,
    workspace_root: &Path,
    writer: &mut TcpStream,
) -> std::io::Result<()> {
    let program = body
        .get("program")
        .and_then(JsonValue::as_str)
        .unwrap_or("");
    let args: Vec<String> = body
        .get("args")
        .and_then(JsonValue::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(JsonValue::as_str)
                .map(ToString::to_string)
                .collect()
        })
        .unwrap_or_default();
    let timeout_ms = body
        .get("timeout_ms")
        .and_then(JsonValue::as_f64)
        .map(|n| n.clamp(50.0, 15_000.0) as u64)
        .unwrap_or(5_000);
    match run_sandboxed_command(
        program,
        &args,
        workspace_root,
        Duration::from_millis(timeout_ms),
    ) {
        Ok(res) => write_json(writer, 200, &res.to_json()),
        Err(err) => write_json(
            writer,
            err.status_code(),
            &JsonValue::object([("detail", JsonValue::from(err.message()))]),
        ),
    }
}

fn handle_preview_create(
    body: &JsonValue,
    store: &ActionPreviewStore,
    writer: &mut TcpStream,
) -> std::io::Result<()> {
    let owner_id = body
        .get("owner_id")
        .and_then(JsonValue::as_str)
        .map(str::trim)
        .unwrap_or("");
    let action = body
        .get("action")
        .and_then(JsonValue::as_str)
        .map(str::trim)
        .unwrap_or("");
    if owner_id.is_empty() || action.is_empty() {
        return write_json(
            writer,
            400,
            &JsonValue::object([(
                "detail",
                JsonValue::from("owner_id and action are required"),
            )]),
        );
    }
    let summary = body
        .get("summary")
        .and_then(JsonValue::as_str)
        .unwrap_or(action);
    let empty_payload = JsonValue::object(std::iter::empty::<(&str, JsonValue)>());
    let payload = body.get("payload").unwrap_or(&empty_payload);
    let ttl_secs = body
        .get("ttl_seconds")
        .and_then(JsonValue::as_f64)
        .map(|v| (v as u64).clamp(1, 3600))
        .unwrap_or(1800);
    let rec = store.create(
        owner_id,
        action,
        summary,
        payload,
        Duration::from_secs(ttl_secs),
    );
    write_json(
        writer,
        200,
        &JsonValue::object([
            ("id", JsonValue::from(rec.id)),
            ("owner_scope_hash", JsonValue::from(rec.owner_scope_hash)),
            ("action", JsonValue::from(rec.action)),
            ("summary", JsonValue::from(rec.summary)),
            ("payload_hash", JsonValue::from(rec.payload_hash)),
            ("created_at", JsonValue::from(rec.created_at)),
        ]),
    )
}

fn handle_preview_consume(
    body: &JsonValue,
    store: &ActionPreviewStore,
    writer: &mut TcpStream,
) -> std::io::Result<()> {
    let owner_id = body
        .get("owner_id")
        .and_then(JsonValue::as_str)
        .map(str::trim)
        .unwrap_or("");
    let preview_id = body
        .get("preview_id")
        .and_then(JsonValue::as_str)
        .map(str::trim)
        .unwrap_or("");
    let expected_hash = body
        .get("expected_hash")
        .and_then(JsonValue::as_str)
        .map(str::trim)
        .unwrap_or("");
    if owner_id.is_empty() || preview_id.is_empty() || expected_hash.is_empty() {
        return write_json(
            writer,
            400,
            &JsonValue::object([(
                "detail",
                JsonValue::from("owner_id, preview_id, and expected_hash are required"),
            )]),
        );
    }
    let expected_action = body.get("expected_action").and_then(JsonValue::as_str);
    match store.consume(owner_id, preview_id, expected_hash, expected_action) {
        Ok(rec) => write_json(
            writer,
            200,
            &JsonValue::object([
                ("consumed", JsonValue::from(true)),
                ("id", JsonValue::from(rec.id)),
                ("action", JsonValue::from(rec.action)),
                ("payload_hash", JsonValue::from(rec.payload_hash)),
            ]),
        ),
        Err(err) => write_json(
            writer,
            err.status_code(),
            &JsonValue::object([("detail", JsonValue::from(err.message()))]),
        ),
    }
}

fn handle_outbound_dispatch(
    body: &JsonValue,
    hub: &ConnectorHub,
    writer: &mut TcpStream,
) -> std::io::Result<()> {
    let endpoint_url = body
        .get("endpoint_url")
        .and_then(JsonValue::as_str)
        .map(str::trim)
        .unwrap_or("");
    if endpoint_url.is_empty() {
        return write_json(
            writer,
            400,
            &JsonValue::object([("detail", JsonValue::from("endpoint_url is required"))]),
        );
    }
    let now_unix = body
        .get("now_unix")
        .and_then(JsonValue::as_f64)
        .map(|n| n as i64)
        .unwrap_or_else(unix_now_secs);
    let token_env = body
        .get("token_env")
        .and_then(JsonValue::as_str)
        .and_then(|name| std::env::var(name).ok());
    match dispatch_next_outbound(hub, now_unix, endpoint_url, token_env.as_deref()) {
        Some(res) => write_json(writer, 200, &res.to_json()),
        None => write_json(
            writer,
            200,
            &JsonValue::object([("dispatched", JsonValue::from(false))]),
        ),
    }
}

fn handle_agent_turn(
    body: &JsonValue,
    gw: &SharedGateway,
    writer: &mut TcpStream,
) -> std::io::Result<()> {
    let Some(llm) = &gw.cfg.direct_llm else {
        return write_json(
            writer,
            503,
            &JsonValue::object([(
                "detail",
                JsonValue::from("Direct Rust LLM is not configured (pass --llm-url)"),
            )]),
        );
    };
    let owner_id = body
        .get("owner_id")
        .or_else(|| body.get("user_id"))
        .and_then(JsonValue::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("default");
    let message = body
        .get("message")
        .and_then(JsonValue::as_str)
        .map(str::trim)
        .unwrap_or("");
    if message.is_empty() {
        return write_json(
            writer,
            400,
            &JsonValue::object([("detail", JsonValue::from("message is required"))]),
        );
    }
    let max_steps = body
        .get("max_steps")
        .and_then(JsonValue::as_f64)
        .map(|n| n as usize)
        .unwrap_or(3);
    let session_id = body
        .get("session_id")
        .and_then(JsonValue::as_str)
        .unwrap_or("agent-default");
    let history = gw.memory.history(owner_id, session_id);
    match llm.run_tool_planning_turn(
        owner_id,
        message,
        &history,
        &gw.cfg.workspace_root,
        &gw.previews,
        max_steps,
    ) {
        Ok(outcome) => {
            if outcome.status == "completed" {
                gw.memory.append_turn(owner_id, session_id, "user", message);
                gw.memory
                    .append_turn(owner_id, session_id, "assistant", &outcome.text);
            }
            write_json(writer, 200, &outcome.to_json())
        }
        Err(err) => write_json(
            writer,
            502,
            &JsonValue::object([("detail", JsonValue::from(err))]),
        ),
    }
}

fn handle_fast_lane_turn(
    body: &JsonValue,
    gw: &SharedGateway,
    writer: &mut TcpStream,
) -> std::io::Result<()> {
    let Some(llm) = &gw.cfg.direct_llm else {
        return write_json(
            writer,
            503,
            &JsonValue::object([(
                "detail",
                JsonValue::from("Direct Rust LLM is not configured (pass --llm-url)"),
            )]),
        );
    };
    let owner_id = body
        .get("owner_id")
        .or_else(|| body.get("user_id"))
        .and_then(JsonValue::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("default");
    let message = body
        .get("message")
        .and_then(JsonValue::as_str)
        .map(str::trim)
        .unwrap_or("");
    if message.is_empty() {
        return write_json(
            writer,
            400,
            &JsonValue::object([("detail", JsonValue::from("message is required"))]),
        );
    }
    let empty_obj = JsonValue::object(std::iter::empty::<(&str, JsonValue)>());
    let context_flags = body.get("context_flags").unwrap_or(&empty_obj);
    let snap = gw.presence.snapshot_json();
    let cloud_snapshot = snap.get("cloud").unwrap_or(&empty_obj);
    let vault_path = default_vault_store_path();
    let vault_key = std::env::var("CURIE_CREDENTIAL_KEY").ok();
    let cloud_override = std::env::var("CURIE_FAST_LANE_TEST_URL").ok();

    match llm.complete_with_fast_lane(
        owner_id,
        message,
        context_flags,
        cloud_snapshot,
        &vault_path,
        vault_key.as_deref(),
        cloud_override.as_deref(),
    ) {
        Ok(outcome) => write_json(writer, 200, &outcome.to_json()),
        Err(err) => write_json(
            writer,
            502,
            &JsonValue::object([("detail", JsonValue::from(err))]),
        ),
    }
}

fn handle_delete(
    route: &str,
    headers: &HashMap<String, String>,
    gw: &SharedGateway,
    writer: &mut TcpStream,
) -> std::io::Result<()> {
    if route == "/companion/v1/wake/enroll" {
        if let Err(err) = validate_browser_csrf(&gw.csrf_token, headers) {
            return write_json(
                writer,
                403,
                &JsonValue::object([("detail", JsonValue::from(err))]),
            );
        }
        return proxy_companion_v1_json(
            gw.cfg.companion_bff.as_ref(),
            "DELETE",
            "/wake/enroll",
            None,
            writer,
        );
    }
    write_json(
        writer,
        404,
        &JsonValue::object([("detail", JsonValue::from("Not found"))]),
    )
}

fn proxy_companion_v1_json(
    bff: Option<&CompanionBffClient>,
    method: &str,
    sub_path: &str,
    body: Option<&[u8]>,
    writer: &mut TcpStream,
) -> std::io::Result<()> {
    let Some(client) = bff else {
        return write_json(
            writer,
            503,
            &JsonValue::object([(
                "detail",
                JsonValue::from("Companion v1 BFF not configured (pass --companion-url)"),
            )]),
        );
    };
    match client.proxy_request(method, sub_path, body, Duration::from_secs(15)) {
        Ok(resp) => write_bytes(
            writer,
            resp.status,
            "application/json; charset=utf-8",
            &resp.body,
        ),
        Err(msg) => write_json(
            writer,
            502,
            &JsonValue::object([("detail", JsonValue::from(msg))]),
        ),
    }
}

fn status_reason(code: u16) -> &'static str {
    match code {
        200 => "OK",
        400 => "Bad Request",
        401 => "Unauthorized",
        403 => "Forbidden",
        404 => "Not Found",
        405 => "Method Not Allowed",
        409 => "Conflict",
        413 => "Payload Too Large",
        422 => "Unprocessable Entity",
        429 => "Too Many Requests",
        500 => "Internal Server Error",
        502 => "Bad Gateway",
        503 => "Service Unavailable",
        _ => "Error",
    }
}

fn write_json(writer: &mut TcpStream, status: u16, payload: &JsonValue) -> std::io::Result<()> {
    let body = payload.to_json_string();
    write_bytes(
        writer,
        status,
        "application/json; charset=utf-8",
        body.as_bytes(),
    )
}

fn write_bytes(
    writer: &mut TcpStream,
    status: u16,
    content_type: &str,
    body: &[u8],
) -> std::io::Result<()> {
    let header = format!(
        "HTTP/1.1 {} {}\r\n\
Content-Type: {}\r\n\
Content-Length: {}\r\n\
Content-Security-Policy: {}\r\n\
X-Content-Type-Options: nosniff\r\n\
X-Frame-Options: DENY\r\n\
Cache-Control: no-store\r\n\
Connection: close\r\n\r\n",
        status,
        status_reason(status),
        content_type,
        body.len(),
        CSP_HEADER
    );
    writer.write_all(header.as_bytes())?;
    writer.write_all(body)?;
    writer.flush()
}
