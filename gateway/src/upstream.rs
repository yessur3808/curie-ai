//! Loopback HTTP/1.1 upstream client for forwarding `/chat` and streaming `/chat/stream`
//! to an existing Curie workflow backend or local `llama.cpp` / `strix-llm` service.

use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpStream;
use std::time::Duration;

use curie_presence::guards::validate_backend_url;
use curie_presence::json::{parse_json, JsonValue};

#[derive(Debug, Clone)]
pub struct LoopbackUpstream {
    pub raw_url: String,
    pub host_port: String,
    pub base_path: String,
    pub auth_token: Option<String>,
}

#[derive(Debug)]
pub struct UpstreamResponse {
    pub status: u16,
    pub body: Vec<u8>,
}

impl LoopbackUpstream {
    pub fn parse(raw: &str, auth_token: Option<String>) -> Result<Self, String> {
        let validated = validate_backend_url(raw)?;
        let (scheme, rest) = validated
            .split_once("://")
            .ok_or_else(|| "Invalid upstream URL".to_string())?;
        if !scheme.eq_ignore_ascii_case("http") {
            return Err(
                "Direct Rust upstream proxy currently supports loopback http:// URLs; place HTTPS Tailscale behind TLS terminator"
                    .to_string(),
            );
        }
        let (authority, base_path) = match rest.find('/') {
            Some(idx) => (&rest[..idx], rest[idx..].trim_end_matches('/').to_string()),
            None => (rest, String::new()),
        };
        let host_port = if authority.contains(':') {
            authority.to_string()
        } else {
            format!("{authority}:80")
        };
        Ok(Self {
            raw_url: validated,
            host_port,
            base_path,
            auth_token,
        })
    }

    pub fn forward_json(
        &self,
        method: &str,
        path: &str,
        body: Option<&[u8]>,
        timeout: Duration,
    ) -> Result<UpstreamResponse, String> {
        let ct = if body.is_some_and(|b| !b.is_empty()) {
            Some("application/json")
        } else {
            None
        };
        self.forward_raw(method, path, ct, body.unwrap_or(&[]), timeout)
    }

    /// Binary-safe raw HTTP/1.1 forwarding preserving exact `Content-Type` (e.g.,
    /// `multipart/form-data; boundary=...` for `/transcribe` and `/analyze-attachment`).
    pub fn forward_raw(
        &self,
        method: &str,
        path: &str,
        content_type: Option<&str>,
        payload: &[u8],
        timeout: Duration,
    ) -> Result<UpstreamResponse, String> {
        let mut stream = TcpStream::connect(&self.host_port)
            .map_err(|e| format!("upstream connect failed: {e}"))?;
        stream
            .set_read_timeout(Some(timeout))
            .map_err(|e| e.to_string())?;
        stream
            .set_write_timeout(Some(Duration::from_secs(15)))
            .map_err(|e| e.to_string())?;

        let full_path = format!("{}{}", self.base_path, path);
        let mut req = format!(
            "{method} {full_path} HTTP/1.1\r\nHost: {}\r\nAccept: application/json\r\nConnection: close\r\n",
            self.host_port
        );
        if let Some(tok) = self.auth_token.as_deref().filter(|s| !s.is_empty()) {
            req.push_str(&format!("Authorization: Bearer {tok}\r\n"));
        }
        if !payload.is_empty() {
            if let Some(ct) = content_type.filter(|s| !s.is_empty()) {
                req.push_str(&format!("Content-Type: {ct}\r\n"));
            }
            req.push_str(&format!("Content-Length: {}\r\n", payload.len()));
        }
        req.push_str("\r\n");
        stream
            .write_all(req.as_bytes())
            .map_err(|e| format!("upstream write header failed: {e}"))?;
        if !payload.is_empty() {
            stream
                .write_all(payload)
                .map_err(|e| format!("upstream write body failed: {e}"))?;
        }
        stream.flush().map_err(|e| e.to_string())?;

        let mut reader = BufReader::new(stream);
        let mut status_line = String::new();
        reader
            .read_line(&mut status_line)
            .map_err(|e| format!("upstream read status failed: {e}"))?;
        let status = status_line
            .split_whitespace()
            .nth(1)
            .and_then(|s| s.parse::<u16>().ok())
            .ok_or_else(|| "malformed upstream HTTP status".to_string())?;

        let mut chunked = false;
        let mut content_length: Option<usize> = None;
        loop {
            let mut line = String::new();
            let n = reader.read_line(&mut line).map_err(|e| e.to_string())?;
            if n == 0 || line == "\r\n" || line == "\n" {
                break;
            }
            if let Some((k, v)) = line.split_once(':') {
                let key = k.trim();
                let val = v.trim();
                if key.eq_ignore_ascii_case("transfer-encoding")
                    && val.to_ascii_lowercase().contains("chunked")
                {
                    chunked = true;
                } else if key.eq_ignore_ascii_case("content-length") {
                    content_length = val.parse::<usize>().ok();
                }
            }
        }

        let out_body = if chunked {
            read_chunked_body(&mut reader)?
        } else if let Some(len) = content_length {
            let mut buf = vec![0u8; len];
            reader.read_exact(&mut buf).map_err(|e| e.to_string())?;
            buf
        } else {
            let mut buf = Vec::new();
            reader.read_to_end(&mut buf).map_err(|e| e.to_string())?;
            buf
        };

        Ok(UpstreamResponse {
            status,
            body: out_body,
        })
    }

    /// Streams raw SSE bytes from upstream `POST /chat/stream` directly to the client socket.
    pub fn stream_sse(
        &self,
        path: &str,
        body: &[u8],
        client: &mut TcpStream,
    ) -> Result<(), String> {
        let mut upstream = TcpStream::connect(&self.host_port)
            .map_err(|e| format!("upstream connect failed: {e}"))?;
        upstream
            .set_read_timeout(Some(Duration::from_secs(60)))
            .map_err(|e| e.to_string())?;
        upstream
            .set_write_timeout(Some(Duration::from_secs(5)))
            .map_err(|e| e.to_string())?;

        let full_path = format!("{}{}", self.base_path, path);
        let mut req = format!(
            "POST {full_path} HTTP/1.1\r\nHost: {}\r\nAccept: text/event-stream\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n",
            self.host_port,
            body.len()
        );
        if let Some(tok) = self.auth_token.as_deref().filter(|s| !s.is_empty()) {
            req.push_str(&format!("Authorization: Bearer {tok}\r\n"));
        }
        req.push_str("\r\n");
        upstream
            .write_all(req.as_bytes())
            .and_then(|_| upstream.write_all(body))
            .and_then(|_| upstream.flush())
            .map_err(|e| format!("upstream stream write failed: {e}"))?;

        let mut reader = BufReader::new(upstream);
        let mut status_line = String::new();
        reader
            .read_line(&mut status_line)
            .map_err(|e| format!("upstream stream status failed: {e}"))?;
        let status = status_line
            .split_whitespace()
            .nth(1)
            .and_then(|s| s.parse::<u16>().ok())
            .unwrap_or(502);
        let mut chunked = false;
        loop {
            let mut line = String::new();
            let n = reader.read_line(&mut line).map_err(|e| e.to_string())?;
            if n == 0 || line == "\r\n" || line == "\n" {
                break;
            }
            if let Some((k, v)) = line.split_once(':') {
                if k.trim().eq_ignore_ascii_case("transfer-encoding")
                    && v.to_ascii_lowercase().contains("chunked")
                {
                    chunked = true;
                }
            }
        }

        if status != 200 {
            return Err(format!("upstream stream returned HTTP {status}"));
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

        if chunked {
            loop {
                let mut size_line = String::new();
                if reader
                    .read_line(&mut size_line)
                    .map_err(|e| e.to_string())?
                    == 0
                {
                    break;
                }
                let hex = size_line.trim().split(';').next().unwrap_or("0");
                let size = usize::from_str_radix(hex, 16).unwrap_or(0);
                if size == 0 {
                    break;
                }
                let mut chunk = vec![0u8; size];
                reader.read_exact(&mut chunk).map_err(|e| e.to_string())?;
                let mut crlf = [0u8; 2];
                let _ = reader.read_exact(&mut crlf);
                client
                    .write_all(&chunk)
                    .and_then(|_| client.flush())
                    .map_err(|e| e.to_string())?;
            }
        } else {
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
        }
        Ok(())
    }

    pub fn parse_json_response(resp: &UpstreamResponse) -> Option<JsonValue> {
        let s = std::str::from_utf8(&resp.body).ok()?;
        parse_json(s).ok()
    }
}

fn read_chunked_body(reader: &mut BufReader<TcpStream>) -> Result<Vec<u8>, String> {
    let mut out = Vec::new();
    loop {
        let mut size_line = String::new();
        if reader
            .read_line(&mut size_line)
            .map_err(|e| e.to_string())?
            == 0
        {
            break;
        }
        let hex = size_line.trim().split(';').next().unwrap_or("0");
        let size = usize::from_str_radix(hex, 16).map_err(|_| "invalid chunk size".to_string())?;
        if size == 0 {
            break;
        }
        let mut chunk = vec![0u8; size];
        reader.read_exact(&mut chunk).map_err(|e| e.to_string())?;
        out.extend_from_slice(&chunk);
        let mut crlf = [0u8; 2];
        let _ = reader.read_exact(&mut crlf);
    }
    Ok(out)
}
