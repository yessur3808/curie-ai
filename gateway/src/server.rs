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
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

use curie_presence::guards::{contains_forbidden_secret_field, inspect_pilot_sensitive_input};
use curie_presence::json::{parse_json, JsonValue};
use curie_presence::state::{now_iso_utc, PresenceStore};

use crate::admission::{validate_chat_request, AdmissionCoordinator, AdmissionOutcome};
use crate::auth::authorize_request;
use crate::metrics::GatewayMetrics;
use crate::upstream::LoopbackUpstream;

const MAX_BODY_BYTES: usize = 131_072;
const CSP_HEADER: &str = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'";

#[derive(Clone)]
pub struct GatewayConfig {
    pub host: String,
    pub port: u16,
    pub web_dir: PathBuf,
    pub api_auth_token: Option<String>,
    pub upstream: Option<LoopbackUpstream>,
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
    let shared = SharedGateway {
        admission: AdmissionCoordinator::new(cfg.max_inflight, cfg.max_per_owner, 512),
        metrics: GatewayMetrics::new(),
        presence,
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

    // Constant-time auth gate matching connectors/api.py
    if !authorize_request(gw.cfg.api_auth_token.as_deref(), method, route, &headers) {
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
        "GET" => handle_get(route, gw, &mut writer, shutdown),
        "POST" => {
            if content_length > MAX_BODY_BYTES {
                write_json(
                    &mut writer,
                    400,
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
                handle_post(route, &body, gw, &mut writer)
            }
        }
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
                JsonValue::from(gw.cfg.upstream.is_some()),
            ),
            (
                "upstream_configured",
                JsonValue::from(gw.cfg.upstream.is_some()),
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
                    JsonValue::from("presence_hud"),
                ]),
            ),
        ]);
        return write_json(writer, 200, &payload);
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
    body_bytes: &[u8],
    gw: &SharedGateway,
    writer: &mut TcpStream,
) -> std::io::Result<()> {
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

    let Some(upstream) = &gw.cfg.upstream else {
        return write_json(
            writer,
            500,
            &JsonValue::object([("detail", JsonValue::from("System not initialized"))]),
        );
    };

    let want_stream = route == "/chat/stream" || validated.stream;
    if want_stream {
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

    match upstream.forward_json("POST", "/chat", Some(raw_body), Duration::from_secs(60)) {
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
    }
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
        "/api/presence/cloud/route-preview" => write_json(
            writer,
            200,
            &JsonValue::object([("status", JsonValue::from("recorded"))]),
        ),
        _ => write_json(
            writer,
            404,
            &JsonValue::object([("detail", JsonValue::from("Unknown presence endpoint"))]),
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
