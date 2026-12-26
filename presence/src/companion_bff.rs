//! Authenticated Loopback BFF Proxy for Curie Companion v1 (`/companion/v1/*`).
//!
//! Matches `docs/ultron-adaptations-contract.md`:
//!   - Browser JS NEVER sees `CURIE_VOICE_API_TOKEN` or `CURIE_COMPANION_OWNER_TOKEN`.
//!   - This trusted Rust loopback BFF injects `Authorization: Bearer <CURIE_VOICE_API_TOKEN>`
//!     on every proxied request (including SSE `/events`) and `X-Curie-Owner-Token`
//!     ONLY on owner-scoped routes (`/wake/enroll`, `/pilot/pending`, `/pilot/decide`,
//!     `/pilot/next`, `/pilot/result`, `/pilot/reset`, `/casual/stop`).
//!   - Enforces loopback Origin + per-process CSRF nonce (`X-Curie-CSRF`) on browser POSTs.
//!   - Normalizes hyphenated backend states (`tool-running`, `approval-needed`) seamlessly.

use std::collections::HashMap;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpStream;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use crate::guards::validate_backend_url;
use crate::json::{parse_json, JsonValue};

/// Companion v1 paths that require the separate owner secret (`X-Curie-Owner-Token`).
const OWNER_SCOPED_PATHS: &[&str] = &[
    "/wake/enroll",
    "/pilot/pending",
    "/pilot/decide",
    "/pilot/next",
    "/pilot/result",
    "/pilot/reset",
    "/casual/stop",
];

/// Normalizes hyphenated Companion v1 state names to internal underscore names.
pub fn normalize_presence_state(raw: &str) -> &'static str {
    match raw.trim() {
        "idle" => "idle",
        "listening" => "listening",
        "thinking" => "thinking",
        "speaking" => "speaking",
        "tool-running" | "tool_running" => "tool_running",
        "approval-needed" | "approval_needed" => "approval_needed",
        "error" => "error",
        _ => "idle",
    }
}

/// Maps internal underscore presence states to Companion v1 hyphenated state names.
pub fn to_companion_v1_state(internal: &str) -> &'static str {
    match internal.trim() {
        "idle" => "idle",
        "listening" => "listening",
        "thinking" => "thinking",
        "speaking" => "speaking",
        "tool_running" | "tool-running" => "tool-running",
        "approval_needed" | "approval-needed" => "approval-needed",
        "error" => "error",
        _ => "idle",
    }
}

pub fn is_owner_scoped_companion_path(subpath: &str) -> bool {
    OWNER_SCOPED_PATHS.contains(&subpath)
}

/// Generates a per-process CSRF nonce for browser-to-BFF POST verification.
pub fn generate_csrf_nonce() -> String {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let pid = std::process::id() as u128;
    // Mix PID, timestamp, and stack address for a per-process loopback nonce
    let stack_hint = (&nanos as *const u128 as usize) as u128;
    let mixed = nanos
        .wrapping_mul(6_364_136_223_846_793_005)
        .wrapping_add(pid << 32)
        ^ stack_hint.rotate_left(17);
    format!("csrf-{mixed:032x}")
}

/// Validates loopback Origin header (when present) and exact CSRF token match.
pub fn validate_browser_csrf(
    expected_csrf: &str,
    headers: &HashMap<String, String>,
) -> Result<(), &'static str> {
    if let Some(origin) = headers.get("origin") {
        let lower = origin.trim().trim_end_matches('/').to_ascii_lowercase();
        let allowed = lower.starts_with("http://127.0.0.1")
            || lower.starts_with("http://localhost")
            || lower.starts_with("http://[::1]");
        if !allowed {
            return Err("Cross-origin POST rejected by loopback BFF CSRF policy");
        }
    }
    let Some(provided) = headers.get("x-curie-csrf").map(|s| s.trim()) else {
        return Err("Missing X-Curie-CSRF nonce header");
    };
    if provided.len() != expected_csrf.len() {
        return Err("Invalid X-Curie-CSRF nonce header");
    }
    let mut diff = 0u8;
    for (&a, &b) in provided
        .as_bytes()
        .iter()
        .zip(expected_csrf.as_bytes().iter())
    {
        diff |= a ^ b;
    }
    if diff != 0 {
        return Err("Invalid X-Curie-CSRF nonce header");
    }
    Ok(())
}

#[derive(Debug, Clone)]
pub struct CompanionBffClient {
    pub raw_base_url: String,
    pub host_port: String,
    pub base_path: String,
    pub voice_token: Option<String>,
    pub owner_token: Option<String>,
}

#[derive(Debug)]
pub struct BffResponse {
    pub status: u16,
    pub body: Vec<u8>,
}

impl CompanionBffClient {
    pub fn new(
        raw_base_url: &str,
        voice_token: Option<String>,
        owner_token: Option<String>,
    ) -> Result<Self, String> {
        let validated = validate_backend_url(raw_base_url)?;
        let (scheme, rest) = validated
            .split_once("://")
            .ok_or_else(|| "Invalid companion URL".to_string())?;
        if !scheme.eq_ignore_ascii_case("http") {
            return Err(
                "Loopback Companion BFF expects http://127.0.0.1:<port>/companion/v1 (use SSH local forward over Tailscale)"
                    .to_string(),
            );
        }
        let (authority, base_path) = match rest.find('/') {
            Some(idx) => (&rest[..idx], rest[idx..].trim_end_matches('/').to_string()),
            None => (rest, "/companion/v1".to_string()),
        };
        let host_port = if authority.contains(':') {
            authority.to_string()
        } else {
            format!("{authority}:80")
        };
        Ok(Self {
            raw_base_url: validated,
            host_port,
            base_path,
            voice_token: voice_token.filter(|s| !s.trim().is_empty()),
            owner_token: owner_token.filter(|s| !s.trim().is_empty()),
        })
    }

    pub fn from_env(raw_base_url: &str) -> Result<Self, String> {
        let voice = std::env::var("CURIE_VOICE_API_TOKEN")
            .ok()
            .or_else(|| std::env::var("CURIE_API_AUTH_TOKEN").ok());
        let owner = std::env::var("CURIE_COMPANION_OWNER_TOKEN").ok();
        Self::new(raw_base_url, voice, owner)
    }

    pub fn proxy_request(
        &self,
        method: &str,
        subpath: &str,
        body: Option<&[u8]>,
        timeout: Duration,
    ) -> Result<BffResponse, String> {
        let mut stream = TcpStream::connect(&self.host_port)
            .map_err(|e| format!("companion bridge unreachable: {e}"))?;
        stream
            .set_read_timeout(Some(timeout))
            .map_err(|e| e.to_string())?;
        stream
            .set_write_timeout(Some(Duration::from_secs(5)))
            .map_err(|e| e.to_string())?;

        let full_path = format!("{}{}", self.base_path, subpath);
        let payload = body.unwrap_or(&[]);
        let mut req = format!(
            "{method} {full_path} HTTP/1.1\r\nHost: {}\r\nAccept: application/json\r\nConnection: close\r\n",
            self.host_port
        );
        if let Some(tok) = &self.voice_token {
            req.push_str(&format!("Authorization: Bearer {}\r\n", tok.trim()));
        }
        if is_owner_scoped_companion_path(subpath) {
            if let Some(owner_tok) = &self.owner_token {
                req.push_str(&format!("X-Curie-Owner-Token: {}\r\n", owner_tok.trim()));
            }
        }
        if !payload.is_empty() || method == "POST" {
            req.push_str(&format!(
                "Content-Type: application/json\r\nContent-Length: {}\r\n",
                payload.len()
            ));
        }
        req.push_str("\r\n");

        let mut wire = req.into_bytes();
        wire.extend_from_slice(payload);
        stream
            .write_all(&wire)
            .and_then(|_| stream.flush())
            .map_err(|e| format!("companion bridge write failed: {e}"))?;

        let mut reader = BufReader::new(stream);
        let mut status_line = String::new();
        reader
            .read_line(&mut status_line)
            .map_err(|e| format!("companion bridge read failed: {e}"))?;
        let status = status_line
            .split_whitespace()
            .nth(1)
            .and_then(|s| s.parse::<u16>().ok())
            .ok_or_else(|| "malformed companion bridge HTTP response".to_string())?;

        let mut content_length: Option<usize> = None;
        loop {
            let mut line = String::new();
            let n = reader.read_line(&mut line).map_err(|e| e.to_string())?;
            if n == 0 || line == "\r\n" || line == "\n" {
                break;
            }
            if let Some((k, v)) = line.split_once(':') {
                if k.trim().eq_ignore_ascii_case("content-length") {
                    content_length = v.trim().parse::<usize>().ok();
                }
            }
        }

        let body_out = if let Some(len) = content_length {
            let mut buf = vec![0u8; len];
            reader.read_exact(&mut buf).map_err(|e| e.to_string())?;
            buf
        } else {
            let mut buf = Vec::new();
            reader.read_to_end(&mut buf).map_err(|e| e.to_string())?;
            buf
        };

        Ok(BffResponse {
            status,
            body: body_out,
        })
    }

    /// Proxies authenticated `GET /companion/v1/events` SSE stream to the browser without
    /// ever exposing `Authorization: Bearer` to browser `EventSource`.
    pub fn stream_events(&self, client: &mut TcpStream) -> Result<(), String> {
        let mut upstream = TcpStream::connect(&self.host_port)
            .map_err(|e| format!("companion SSE connect failed: {e}"))?;
        upstream
            .set_read_timeout(Some(Duration::from_secs(60)))
            .map_err(|e| e.to_string())?;
        upstream
            .set_write_timeout(Some(Duration::from_secs(5)))
            .map_err(|e| e.to_string())?;

        let full_path = format!("{}/events", self.base_path);
        let mut req = format!(
            "GET {full_path} HTTP/1.1\r\nHost: {}\r\nAccept: text/event-stream\r\nConnection: close\r\n",
            self.host_port
        );
        if let Some(tok) = &self.voice_token {
            req.push_str(&format!("Authorization: Bearer {}\r\n", tok.trim()));
        }
        req.push_str("\r\n");
        upstream
            .write_all(req.as_bytes())
            .and_then(|_| upstream.flush())
            .map_err(|e| format!("companion SSE write failed: {e}"))?;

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
            return Err(format!("companion SSE returned HTTP {status}"));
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

        let mut buf = [0u8; 2048];
        loop {
            let n = reader.read(&mut buf).map_err(|e| e.to_string())?;
            if n == 0 {
                break;
            }
            client
                .write_all(&buf[..n])
                .and_then(|_| client.flush())
                .map_err(|e| e.to_string())?;
        }
        Ok(())
    }

    pub fn parse_json(resp: &BffResponse) -> Option<JsonValue> {
        std::str::from_utf8(&resp.body)
            .ok()
            .and_then(|s| parse_json(s).ok())
    }
}
