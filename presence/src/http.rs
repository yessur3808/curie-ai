//! Zero-dependency, loopback-only HTTP/1.1 + SSE server for Curie Presence HUD.

use std::collections::HashMap;
use std::fs;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::Duration;

use crate::companion_bff::{generate_csrf_nonce, validate_browser_csrf, CompanionBffClient};
use crate::guards::{contains_forbidden_secret_field, inspect_pilot_sensitive_input};
use crate::json::{parse_json, JsonValue};
use crate::state::PresenceStore;

const MAX_BODY_BYTES: usize = 270_000;

const COMPANION_V1_POST_ALLOWLIST: &[&str] = &[
    "/presence",
    "/pilot/plans",
    "/pilot/decide",
    "/pilot/next",
    "/pilot/result",
    "/pilot/stop",
    "/pilot/reset",
    "/casual/preview",
    "/casual",
    "/casual/stop",
];

const CSP_HEADER: &str = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'";

pub struct RunningServer {
    pub addr: SocketAddr,
    shutdown: Arc<AtomicBool>,
    handle: Option<thread::JoinHandle<()>>,
}

impl RunningServer {
    pub fn stop(mut self) {
        self.shutdown.store(true, Ordering::SeqCst);
        let _ = TcpStream::connect(self.addr);
        if let Some(handle) = self.handle.take() {
            let _ = handle.join();
        }
    }
}

impl Drop for RunningServer {
    fn drop(&mut self) {
        self.shutdown.store(true, Ordering::SeqCst);
        let _ = TcpStream::connect(self.addr);
        if let Some(handle) = self.handle.take() {
            let _ = handle.join();
        }
    }
}

pub fn start_server(
    port: u16,
    web_dir: PathBuf,
    store: PresenceStore,
) -> std::io::Result<RunningServer> {
    start_server_with_bff(port, web_dir, store, None)
}

pub fn start_server_with_bff(
    port: u16,
    web_dir: PathBuf,
    store: PresenceStore,
    companion_bff: Option<CompanionBffClient>,
) -> std::io::Result<RunningServer> {
    let listener = TcpListener::bind(("127.0.0.1", port))?;
    let addr = listener.local_addr()?;
    let shutdown = Arc::new(AtomicBool::new(false));
    let shutdown_clone = Arc::clone(&shutdown);
    let csrf_nonce = Arc::new(generate_csrf_nonce());

    let handle = thread::spawn(move || {
        for incoming in listener.incoming() {
            if shutdown_clone.load(Ordering::SeqCst) {
                break;
            }
            if let Ok(stream) = incoming {
                let st = store.clone();
                let dir = web_dir.clone();
                let bff = companion_bff.clone();
                let csrf = Arc::clone(&csrf_nonce);
                let stop_flag = Arc::clone(&shutdown_clone);
                thread::spawn(move || {
                    let _ = handle_connection(stream, &dir, &st, bff.as_ref(), &csrf, &stop_flag);
                });
            }
        }
    });

    Ok(RunningServer {
        addr,
        shutdown,
        handle: Some(handle),
    })
}

fn static_asset(path: &str) -> Option<(&'static str, &'static str)> {
    match path {
        "/" | "/index.html" => Some(("index.html", "text/html; charset=utf-8")),
        "/styles.css" => Some(("styles.css", "text/css; charset=utf-8")),
        "/app.js" => Some(("app.js", "application/javascript; charset=utf-8")),
        "/state.js" => Some(("state.js", "application/javascript; charset=utf-8")),
        "/contract_adapter.js" => Some((
            "contract_adapter.js",
            "application/javascript; charset=utf-8",
        )),
        "/orb_renderer.js" => Some(("orb_renderer.js", "application/javascript; charset=utf-8")),
        "/audio_capture.js" => Some(("audio_capture.js", "application/javascript; charset=utf-8")),
        _ => None,
    }
}

fn handle_connection(
    stream: TcpStream,
    web_dir: &PathBuf,
    store: &PresenceStore,
    companion_bff: Option<&CompanionBffClient>,
    csrf_nonce: &str,
    shutdown: &AtomicBool,
) -> std::io::Result<()> {
    stream.set_read_timeout(Some(Duration::from_secs(5)))?;
    stream.set_write_timeout(Some(Duration::from_secs(5)))?;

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
        if let Some((name, val)) = line.split_once(':') {
            let key = name.trim().to_ascii_lowercase();
            let value = val.trim().to_string();
            if key == "content-length" {
                content_length = value.parse::<usize>().unwrap_or(usize::MAX);
            }
            headers.insert(key, value);
        }
    }

    match method {
        "GET" => handle_get(
            route,
            web_dir,
            store,
            companion_bff,
            csrf_nonce,
            &mut writer,
            shutdown,
        ),
        "POST" => {
            if content_length > MAX_BODY_BYTES {
                return write_json(
                    &mut writer,
                    413,
                    &JsonValue::object([(
                        "detail",
                        JsonValue::from("Request body exceeds size limit"),
                    )]),
                );
            }
            let mut body_buf = vec![0u8; content_length];
            if content_length > 0 {
                reader.read_exact(&mut body_buf)?;
            }
            if let Some(subpath) = route.strip_prefix("/companion/v1") {
                return handle_companion_v1_mutation(
                    "POST",
                    subpath,
                    &headers,
                    &body_buf,
                    companion_bff,
                    csrf_nonce,
                    &mut writer,
                );
            }
            handle_post(route, &body_buf, store, &mut writer)
        }
        "DELETE" => {
            if let Some(subpath) = route.strip_prefix("/companion/v1") {
                return handle_companion_v1_mutation(
                    "DELETE",
                    subpath,
                    &headers,
                    &[],
                    companion_bff,
                    csrf_nonce,
                    &mut writer,
                );
            }
            write_json(
                &mut writer,
                405,
                &JsonValue::object([("detail", JsonValue::from("Method not allowed"))]),
            )
        }
        _ => write_json(
            &mut writer,
            405,
            &JsonValue::object([("detail", JsonValue::from("Method not allowed"))]),
        ),
    }
}

fn handle_companion_v1_mutation(
    method: &str,
    subpath: &str,
    headers: &HashMap<String, String>,
    body_buf: &[u8],
    companion_bff: Option<&CompanionBffClient>,
    csrf_nonce: &str,
    writer: &mut TcpStream,
) -> std::io::Result<()> {
    if let Err(msg) = validate_browser_csrf(csrf_nonce, headers) {
        return write_json(
            writer,
            403,
            &JsonValue::object([("detail", JsonValue::from(msg))]),
        );
    }
    let allowed = (method == "POST" && COMPANION_V1_POST_ALLOWLIST.contains(&subpath))
        || (method == "DELETE" && subpath == "/wake/enroll");
    if !allowed {
        return write_json(
            writer,
            404,
            &JsonValue::object([("detail", JsonValue::from("Unknown Companion v1 route"))]),
        );
    }
    let Some(bff) = companion_bff else {
        return write_json(
            writer,
            503,
            &JsonValue::object([(
                "detail",
                JsonValue::from("Companion v1 bridge is not configured on this BFF"),
            )]),
        );
    };
    match bff.proxy_request(method, subpath, Some(body_buf), Duration::from_secs(30)) {
        Ok(resp) => write_bytes(
            writer,
            resp.status,
            "application/json; charset=utf-8",
            &resp.body,
        ),
        Err(err) => write_json(
            writer,
            503,
            &JsonValue::object([("detail", JsonValue::from(err))]),
        ),
    }
}

fn handle_get(
    route: &str,
    web_dir: &PathBuf,
    store: &PresenceStore,
    companion_bff: Option<&CompanionBffClient>,
    csrf_nonce: &str,
    writer: &mut TcpStream,
    shutdown: &AtomicBool,
) -> std::io::Result<()> {
    if route == "/api/presence/csrf" {
        return write_json(
            writer,
            200,
            &JsonValue::object([
                ("csrf_token", JsonValue::from(csrf_nonce)),
                (
                    "companion_v1_configured",
                    JsonValue::from(companion_bff.is_some()),
                ),
            ]),
        );
    }

    if let Some(subpath) = route.strip_prefix("/companion/v1") {
        let Some(bff) = companion_bff else {
            return write_json(
                writer,
                404,
                &JsonValue::object([(
                    "detail",
                    JsonValue::from("Companion v1 bridge not configured; running mock adapter"),
                )]),
            );
        };
        if subpath == "/events" {
            return match bff.stream_events(writer) {
                Ok(()) => Ok(()),
                Err(err) => write_json(
                    writer,
                    503,
                    &JsonValue::object([("detail", JsonValue::from(err))]),
                ),
            };
        }
        if matches!(subpath, "/status" | "/pilot/pending") {
            return match bff.proxy_request("GET", subpath, None, Duration::from_secs(10)) {
                Ok(resp) => write_bytes(
                    writer,
                    resp.status,
                    "application/json; charset=utf-8",
                    &resp.body,
                ),
                Err(err) => write_json(
                    writer,
                    503,
                    &JsonValue::object([("detail", JsonValue::from(err))]),
                ),
            };
        }
        return write_json(
            writer,
            404,
            &JsonValue::object([("detail", JsonValue::from("Unknown Companion v1 GET route"))]),
        );
    }
    if let Some((filename, content_type)) = static_asset(route) {
        let canonical_dir = fs::canonicalize(web_dir)?;
        let candidate = fs::canonicalize(web_dir.join(filename));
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

    if route == "/api/presence/state" {
        return write_json(writer, 200, &store.snapshot_json());
    }

    if route == "/api/presence/events" {
        return handle_sse(store, writer, shutdown);
    }

    write_json(
        writer,
        404,
        &JsonValue::object([("detail", JsonValue::from("Not found"))]),
    )
}

fn handle_sse(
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
    store: &PresenceStore,
    writer: &mut TcpStream,
) -> std::io::Result<()> {
    let body = if body_bytes.is_empty() {
        JsonValue::object(std::iter::empty::<(&str, JsonValue)>())
    } else {
        let text = match std::str::from_utf8(body_bytes) {
            Ok(s) => s,
            Err(_) => {
                return write_json(
                    writer,
                    400,
                    &JsonValue::object([("detail", JsonValue::from("Invalid UTF-8 body"))]),
                );
            }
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

    if contains_forbidden_secret_field(&body) {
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
        "/api/presence/state/transition" => match store.transition_presence(&body) {
            Ok(v) => write_json(writer, 200, &v),
            Err(e) => write_json(
                writer,
                e.status_code(),
                &JsonValue::object([("detail", JsonValue::from(e.message()))]),
            ),
        },
        "/api/presence/wake/config" => match store.update_wake_config(&body) {
            Ok(v) => write_json(writer, 200, &v),
            Err(e) => write_json(
                writer,
                e.status_code(),
                &JsonValue::object([("detail", JsonValue::from(e.message()))]),
            ),
        },
        "/api/presence/wake/enroll" => match store.record_wake_enrollment(&body) {
            Ok(v) => write_json(writer, 200, &v),
            Err(e) => write_json(
                writer,
                e.status_code(),
                &JsonValue::object([("detail", JsonValue::from(e.message()))]),
            ),
        },
        "/api/presence/wake/reset" => write_json(writer, 200, &store.reset_wake_voiceprint()),
        "/api/presence/wake/verify" => write_json(writer, 200, &store.verify_wake_speaker(&body)),
        "/api/presence/pilot/config" => write_json(writer, 200, &store.update_pilot_config(&body)),
        "/api/presence/pilot/approve" => match store.decide_pilot_plan(&body, true) {
            Ok(v) => write_json(writer, 200, &v),
            Err(e) => write_json(
                writer,
                e.status_code(),
                &JsonValue::object([("detail", JsonValue::from(e.message()))]),
            ),
        },
        "/api/presence/pilot/deny" => match store.decide_pilot_plan(&body, false) {
            Ok(v) => write_json(writer, 200, &v),
            Err(e) => write_json(
                writer,
                e.status_code(),
                &JsonValue::object([("detail", JsonValue::from(e.message()))]),
            ),
        },
        "/api/presence/pilot/emergency-stop" => {
            write_json(writer, 200, &store.set_pilot_emergency_stop(&body))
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
        "/api/presence/cloud/config" => match store.update_cloud_config(&body) {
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
        413 => "Payload Too Large",
        422 => "Unprocessable Entity",
        429 => "Too Many Requests",
        503 => "Service Unavailable",
        _ => "Internal Server Error",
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
