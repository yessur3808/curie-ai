//! Phase 3E — Pure-Rust Infisical Remote Vault Client matching `services/infisical_store.py`.
//!
//! Security invariants:
//!   - Base URL must be `https://...` or loopback `http://127.0.0.1` / `localhost` / `[::1]`.
//!   - Never follows HTTP redirects (blocks redirect-based SSRF/credential leakage).
//!   - Config file loading refuses symlinks and any permissions looser than `0600`.
//!   - `secretPath` must begin with `/` and contain no `..` path segments.
//!   - Max response size strictly capped at 2 MiB; HTTPS uses `/usr/bin/curl --proto =https --tlsv1.2 -K -`
//!     so Bearer/client credentials are passed over stdin and never appear in argv.

use std::fs;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpStream;
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use curie_presence::json::{parse_json, JsonValue};

#[cfg(unix)]
use std::os::unix::fs::PermissionsExt;

pub const DEFAULT_INFISICAL_URL: &str = "http://127.0.0.1:18784";
pub const MAX_INFISICAL_RESPONSE: usize = 2 * 1024 * 1024;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct InfisicalError {
    pub status: Option<u16>,
    pub reason: String,
}

impl InfisicalError {
    pub fn reason(msg: impl Into<String>) -> Self {
        Self {
            status: None,
            reason: msg.into(),
        }
    }

    pub fn http(status: u16, msg: impl Into<String>) -> Self {
        Self {
            status: Some(status),
            reason: msg.into(),
        }
    }
}

#[derive(Debug, Clone)]
pub struct InfisicalConfig {
    pub base_url: String,
    pub project_id: String,
    pub environment: String,
    pub secret_path: String,
    pub service_token: Option<String>,
    pub client_id: Option<String>,
    pub client_secret: Option<String>,
}

/// Validates that the Infisical base URL is HTTPS or loopback HTTP.
pub fn validate_infisical_url(raw: &str) -> Result<String, InfisicalError> {
    let trimmed = raw.trim().trim_end_matches('/');
    let Some((scheme, rest)) = trimmed.split_once("://") else {
        return Err(InfisicalError::reason("invalid_vault_url"));
    };
    let authority = rest.split('/').next().unwrap_or("");
    if authority.is_empty() || authority.contains('@') {
        return Err(InfisicalError::reason("invalid_vault_url"));
    }
    let host = if authority.starts_with('[') {
        authority
            .split(']')
            .next()
            .map(|h| h.trim_start_matches('['))
            .unwrap_or("")
    } else {
        authority.split(':').next().unwrap_or("")
    };
    if scheme.eq_ignore_ascii_case("https") && !host.is_empty() {
        return Ok(trimmed.to_string());
    }
    if scheme.eq_ignore_ascii_case("http") && matches!(host, "127.0.0.1" | "localhost" | "::1") {
        return Ok(trimmed.to_string());
    }
    Err(InfisicalError::reason("invalid_vault_url"))
}

/// Loads a private Infisical JSON config file, refusing symlinks and permissions looser than `0600`.
pub fn load_private_infisical_config(path: &Path) -> Result<InfisicalConfig, InfisicalError> {
    let meta =
        fs::symlink_metadata(path).map_err(|_| InfisicalError::reason("config_unreadable"))?;
    if meta.file_type().is_symlink() || !meta.is_file() {
        return Err(InfisicalError::reason("insecure_config_permissions"));
    }
    #[cfg(unix)]
    {
        if (meta.permissions().mode() & 0o077) != 0 {
            return Err(InfisicalError::reason("insecure_config_permissions"));
        }
    }
    let text = fs::read_to_string(path).map_err(|_| InfisicalError::reason("config_unreadable"))?;
    let parsed = parse_json(&text).map_err(|_| InfisicalError::reason("invalid_config_json"))?;
    if parsed.as_object().is_none() {
        return Err(InfisicalError::reason("config_not_object"));
    }
    InfisicalConfig::from_json(&parsed)
}

impl InfisicalConfig {
    pub fn from_json(obj: &JsonValue) -> Result<Self, InfisicalError> {
        let env_url = std::env::var("CURIE_VAULT_URL").ok();
        let raw_url = obj
            .get("baseUrl")
            .and_then(JsonValue::as_str)
            .or(env_url.as_deref())
            .unwrap_or(DEFAULT_INFISICAL_URL);
        let base_url = validate_infisical_url(raw_url)?;

        let secret_path = obj
            .get("secretPath")
            .and_then(JsonValue::as_str)
            .unwrap_or("/curie")
            .to_string();
        if !secret_path.starts_with('/') || secret_path.split('/').any(|seg| seg == "..") {
            return Err(InfisicalError::reason("invalid_secret_path"));
        }

        let project_id = obj
            .get("projectId")
            .and_then(JsonValue::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .ok_or_else(|| InfisicalError::reason("invalid_project_config"))?
            .to_string();

        let environment = obj
            .get("environment")
            .and_then(JsonValue::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or("prod")
            .to_string();

        let service_token = obj
            .get("serviceToken")
            .and_then(JsonValue::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(ToString::to_string);
        let client_id = obj
            .get("clientId")
            .and_then(JsonValue::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(ToString::to_string);
        let client_secret = obj
            .get("clientSecret")
            .and_then(JsonValue::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(ToString::to_string);

        Ok(Self {
            base_url,
            project_id,
            environment,
            secret_path,
            service_token,
            client_id,
            client_secret,
        })
    }
}

#[derive(Debug)]
struct TokenState {
    access_token: Option<String>,
    expires_at: Option<Instant>,
}

#[derive(Clone)]
pub struct InfisicalClient {
    cfg: InfisicalConfig,
    auth: Arc<Mutex<TokenState>>,
}

impl InfisicalClient {
    pub fn new(cfg: InfisicalConfig) -> Self {
        let initial = cfg.service_token.clone();
        Self {
            cfg,
            auth: Arc::new(Mutex::new(TokenState {
                access_token: initial,
                expires_at: None,
            })),
        }
    }

    pub fn from_file(path: &Path) -> Result<Self, InfisicalError> {
        Ok(Self::new(load_private_infisical_config(path)?))
    }

    fn ensure_token(&self, force_refresh: bool) -> Result<String, InfisicalError> {
        let mut guard = self.auth.lock().expect("infisical auth lock poisoned");
        if let Some(svc) = &self.cfg.service_token {
            return Ok(svc.clone());
        }
        if !force_refresh {
            if let (Some(tok), Some(exp)) = (&guard.access_token, guard.expires_at) {
                if Instant::now() < exp {
                    return Ok(tok.clone());
                }
            }
        }
        let Some(client_id) = &self.cfg.client_id else {
            return Err(InfisicalError::reason("missing_auth_credentials"));
        };
        let Some(client_secret) = &self.cfg.client_secret else {
            return Err(InfisicalError::reason("missing_auth_credentials"));
        };
        let body = JsonValue::object([
            ("clientId", JsonValue::from(client_id.as_str())),
            ("clientSecret", JsonValue::from(client_secret.as_str())),
        ])
        .to_json_string();
        let resp = self.raw_request(
            "POST",
            "/api/v1/auth/universal-auth/login",
            Some(body.as_bytes()),
            None,
        )?;
        let token = resp
            .get("accessToken")
            .and_then(JsonValue::as_str)
            .filter(|s| !s.is_empty())
            .ok_or_else(|| InfisicalError::reason("invalid_auth_response"))?
            .to_string();
        let ttl = resp
            .get("expiresIn")
            .and_then(JsonValue::as_f64)
            .filter(|&v| v > 0.0)
            .ok_or_else(|| InfisicalError::reason("invalid_auth_response"))?;
        let margin = (ttl / 2.0).min(30.0);
        let effective = (ttl - margin).max(1.0);
        guard.access_token = Some(token.clone());
        guard.expires_at = Some(Instant::now() + Duration::from_secs_f64(effective));
        Ok(token)
    }

    fn request_authed(
        &self,
        method: &str,
        path: &str,
        body: Option<&[u8]>,
    ) -> Result<JsonValue, InfisicalError> {
        let token = self.ensure_token(false)?;
        match self.raw_request(method, path, body, Some(&token)) {
            Ok(v) => Ok(v),
            Err(err) if err.status == Some(401) && self.cfg.service_token.is_none() => {
                let refreshed = self.ensure_token(true)?;
                self.raw_request(method, path, body, Some(&refreshed))
            }
            Err(err) => Err(err),
        }
    }

    /// Reads a secret by key (`GET /api/v4/secrets/<key>`). Returns `Ok(None)` on 404.
    pub fn get_secret(&self, key: &str) -> Result<Option<String>, InfisicalError> {
        let query = format!(
            "projectId={}&environment={}&secretPath={}&viewSecretValue=true&expandSecretReferences=false&includeImports=false",
            url_encode(&self.cfg.project_id),
            url_encode(&self.cfg.environment),
            url_encode(&self.cfg.secret_path),
        );
        let path = format!("/api/v4/secrets/{}?{query}", url_encode(key));
        let res = match self.request_authed("GET", &path, None) {
            Ok(v) => v,
            Err(err) if err.status == Some(404) => return Ok(None),
            Err(err) => return Err(err),
        };
        let secret = res
            .get("secret")
            .and_then(JsonValue::as_object)
            .ok_or_else(|| InfisicalError::reason("missing_secret_payload"))?;
        if secret
            .get("secretValueHidden")
            .and_then(JsonValue::as_bool)
            .unwrap_or(false)
        {
            return Err(InfisicalError::reason("secret_value_hidden"));
        }
        let val = secret
            .get("secretValue")
            .and_then(JsonValue::as_str)
            .ok_or_else(|| InfisicalError::reason("invalid_secret_value"))?;
        Ok(Some(val.to_string()))
    }

    /// Writes or updates a secret (`PATCH`, falling back to `POST` on 404).
    pub fn set_secret(&self, key: &str, value: &str) -> Result<(), InfisicalError> {
        let path = format!("/api/v4/secrets/{}", url_encode(key));
        let body = JsonValue::object([
            ("projectId", JsonValue::from(self.cfg.project_id.as_str())),
            (
                "environment",
                JsonValue::from(self.cfg.environment.as_str()),
            ),
            ("secretPath", JsonValue::from(self.cfg.secret_path.as_str())),
            ("secretValue", JsonValue::from(value)),
            ("type", JsonValue::from("shared")),
            ("skipMultilineEncoding", JsonValue::from(true)),
        ])
        .to_json_string();
        let res = match self.request_authed("PATCH", &path, Some(body.as_bytes())) {
            Ok(v) => v,
            Err(err) if err.status == Some(404) => {
                match self.request_authed("POST", &path, Some(body.as_bytes())) {
                    Ok(v) => v,
                    Err(conflict)
                        if matches!(conflict.status, Some(400 | 409))
                            && self.get_secret(key)?.is_some() =>
                    {
                        self.request_authed("PATCH", &path, Some(body.as_bytes()))?
                    }
                    Err(other) => return Err(other),
                }
            }
            Err(err) => return Err(err),
        };
        if res.get("approval").is_some() {
            return Err(InfisicalError::reason("approval_required_refused"));
        }
        Ok(())
    }

    /// Deletes a secret (`DELETE /api/v4/secrets/<key>`). Returns `Ok(false)` on 404.
    pub fn delete_secret(&self, key: &str) -> Result<bool, InfisicalError> {
        let path = format!("/api/v4/secrets/{}", url_encode(key));
        let body = JsonValue::object([
            ("projectId", JsonValue::from(self.cfg.project_id.as_str())),
            (
                "environment",
                JsonValue::from(self.cfg.environment.as_str()),
            ),
            ("secretPath", JsonValue::from(self.cfg.secret_path.as_str())),
        ])
        .to_json_string();
        let res = match self.request_authed("DELETE", &path, Some(body.as_bytes())) {
            Ok(v) => v,
            Err(err) if err.status == Some(404) => return Ok(false),
            Err(err) => return Err(err),
        };
        if res.get("approval").is_some() {
            return Err(InfisicalError::reason("approval_required_refused"));
        }
        Ok(true)
    }

    /// Boolean-only status summary (never exposes tokens or secret values).
    pub fn status_json(&self) -> JsonValue {
        JsonValue::object([
            ("backend", JsonValue::from("infisical_rust")),
            ("base_url", JsonValue::from(self.cfg.base_url.as_str())),
            (
                "environment",
                JsonValue::from(self.cfg.environment.as_str()),
            ),
            (
                "secret_path",
                JsonValue::from(self.cfg.secret_path.as_str()),
            ),
            (
                "auth_mode",
                JsonValue::from(if self.cfg.service_token.is_some() {
                    "service_token"
                } else {
                    "universal_auth"
                }),
            ),
            ("plaintextFilesForbidden", JsonValue::from(true)),
        ])
    }

    fn raw_request(
        &self,
        method: &str,
        path: &str,
        body: Option<&[u8]>,
        token: Option<&str>,
    ) -> Result<JsonValue, InfisicalError> {
        let full_url = format!("{}{path}", self.cfg.base_url);
        let (status, raw) = if full_url.starts_with("http://") {
            loopback_http_request(&self.cfg.base_url, method, path, body, token)?
        } else {
            https_curl_request(&full_url, method, body, token)?
        };

        if (300..400).contains(&status) {
            return Err(InfisicalError::http(status, "redirect_blocked"));
        }
        if status >= 400 {
            return Err(InfisicalError::http(status, format!("HTTP {status}")));
        }
        if raw.len() > MAX_INFISICAL_RESPONSE {
            return Err(InfisicalError::reason("response_too_large"));
        }
        let text = std::str::from_utf8(&raw)
            .map_err(|_| InfisicalError::reason("connection_or_decode_error"))?;
        let parsed =
            parse_json(text).map_err(|_| InfisicalError::reason("connection_or_decode_error"))?;
        if parsed.as_object().is_none() {
            return Err(InfisicalError::reason("response_not_object"));
        }
        Ok(parsed)
    }
}

fn loopback_http_request(
    base_url: &str,
    method: &str,
    path: &str,
    body: Option<&[u8]>,
    token: Option<&str>,
) -> Result<(u16, Vec<u8>), InfisicalError> {
    let rest = base_url
        .strip_prefix("http://")
        .ok_or_else(|| InfisicalError::reason("invalid_vault_url"))?;
    let (authority, base_path) = match rest.find('/') {
        Some(i) => (&rest[..i], rest[i..].trim_end_matches('/')),
        None => (rest, ""),
    };
    let host_port = if authority.contains(':') {
        authority.to_string()
    } else {
        format!("{authority}:80")
    };
    let mut stream = TcpStream::connect(&host_port)
        .map_err(|_| InfisicalError::reason("connection_or_decode_error"))?;
    let _ = stream.set_read_timeout(Some(Duration::from_secs(8)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(5)));

    let payload = body.unwrap_or(&[]);
    let mut req = format!(
        "{method} {base_path}{path} HTTP/1.1\r\nHost: {host_port}\r\nAccept: application/json\r\nConnection: close\r\n"
    );
    if let Some(tok) = token {
        req.push_str(&format!("Authorization: Bearer {tok}\r\n"));
    }
    if body.is_some() {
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
        .map_err(|_| InfisicalError::reason("connection_or_decode_error"))?;

    let mut reader = BufReader::new(stream);
    let mut status_line = String::new();
    reader
        .read_line(&mut status_line)
        .map_err(|_| InfisicalError::reason("connection_or_decode_error"))?;
    let status = status_line
        .split_whitespace()
        .nth(1)
        .and_then(|s| s.parse::<u16>().ok())
        .ok_or_else(|| InfisicalError::reason("connection_or_decode_error"))?;
    let mut content_len: Option<usize> = None;
    loop {
        let mut line = String::new();
        let n = reader
            .read_line(&mut line)
            .map_err(|_| InfisicalError::reason("connection_or_decode_error"))?;
        if n == 0 || line == "\r\n" || line == "\n" {
            break;
        }
        if let Some((k, v)) = line.split_once(':') {
            if k.trim().eq_ignore_ascii_case("content-length") {
                content_len = v.trim().parse::<usize>().ok();
            }
        }
    }
    if let Some(len) = content_len {
        if len > MAX_INFISICAL_RESPONSE {
            return Err(InfisicalError::reason("response_too_large"));
        }
        let mut buf = vec![0u8; len];
        reader
            .read_exact(&mut buf)
            .map_err(|_| InfisicalError::reason("connection_or_decode_error"))?;
        return Ok((status, buf));
    }
    let mut buf = Vec::new();
    let mut limited = reader.take((MAX_INFISICAL_RESPONSE + 1) as u64);
    limited
        .read_to_end(&mut buf)
        .map_err(|_| InfisicalError::reason("connection_or_decode_error"))?;
    Ok((status, buf))
}

fn https_curl_request(
    full_url: &str,
    method: &str,
    body: Option<&[u8]>,
    token: Option<&str>,
) -> Result<(u16, Vec<u8>), InfisicalError> {
    let escaped_url = full_url.replace(['\\', '"', '\r', '\n'], "");
    let mut cfg = format!(
        "url = \"{escaped_url}\"\nrequest = \"{method}\"\nheader = \"Accept: application/json\"\n"
    );
    if let Some(tok) = token {
        let clean = tok.replace(['\\', '"', '\r', '\n'], "");
        cfg.push_str(&format!("header = \"Authorization: Bearer {clean}\"\n"));
    }
    if let Some(raw) = body {
        let body_str = std::str::from_utf8(raw)
            .map_err(|_| InfisicalError::reason("connection_or_decode_error"))?;
        let escaped_body = body_str.replace('\\', "\\\\").replace('"', "\\\"");
        cfg.push_str("header = \"Content-Type: application/json\"\n");
        cfg.push_str(&format!("data-raw = \"{escaped_body}\"\n"));
    }

    let mut child = Command::new("/usr/bin/curl")
        .args([
            "--silent",
            "--show-error",
            "--proto",
            "=https",
            "--tlsv1.2",
            "--max-time",
            "8",
            "--noproxy",
            "*",
            "-w",
            "\n%{http_code}",
            "-K",
            "-",
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|_| InfisicalError::reason("connection_or_decode_error"))?;
    if let Some(mut stdin) = child.stdin.take() {
        let _ = stdin.write_all(cfg.as_bytes());
    }
    let output = child
        .wait_with_output()
        .map_err(|_| InfisicalError::reason("connection_or_decode_error"))?;
    if !output.status.success() {
        return Err(InfisicalError::reason("connection_or_decode_error"));
    }
    let stdout = output.stdout;
    let split = stdout
        .iter()
        .rposition(|&b| b == b'\n')
        .ok_or_else(|| InfisicalError::reason("connection_or_decode_error"))?;
    let status = std::str::from_utf8(&stdout[split + 1..])
        .ok()
        .and_then(|s| s.trim().parse::<u16>().ok())
        .ok_or_else(|| InfisicalError::reason("connection_or_decode_error"))?;
    Ok((status, stdout[..split].to_vec()))
}

pub fn url_encode(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    for &b in input.as_bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}
