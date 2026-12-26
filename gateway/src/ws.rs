//! Zero-dependency RFC-6455 WebSocket server handler for `/ws/chat`.
//!
//! Parity with `connectors/api.py`:
//!   - Origin allowlist (`127.0.0.1`, `localhost`, `::1`, plus `CURIE_ALLOWED_ORIGINS`)
//!   - Constant-time token check via `Authorization: Bearer`, `X-Curie-Api-Token`, or `?token=`
//!   - Single-owner session pinning (`"A live session cannot change users"`)
//!   - Supports streaming (`stream: true` -> `delta` + `done` frames) and non-streaming turns
//!   - Bounded 64 KiB frame limit, Ping/Pong, and graceful Close frames

use std::collections::HashMap;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpStream;
use std::time::Duration;

use curie_presence::json::{parse_json, JsonValue};

use crate::auth::{constant_time_eq, extract_request_token};
use crate::crypto::{base64_encode, sha1};
use crate::upstream::LoopbackUpstream;

const WS_GUID: &str = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";
const MAX_WS_PAYLOAD: usize = 65_536;

pub fn websocket_accept_key(sec_websocket_key: &str) -> String {
    let mut combined = String::with_capacity(sec_websocket_key.len() + WS_GUID.len());
    combined.push_str(sec_websocket_key.trim());
    combined.push_str(WS_GUID);
    base64_encode(&sha1(combined.as_bytes()))
}

pub fn is_allowed_ws_origin(origin: Option<&str>, extra_csv: Option<&str>) -> bool {
    let Some(raw) = origin.map(str::trim).filter(|s| !s.is_empty()) else {
        return true;
    };
    let lower = raw.trim_end_matches('/').to_ascii_lowercase();
    if let Some((scheme, rest)) = lower.split_once("://") {
        if scheme == "http" || scheme == "https" {
            let authority = rest.split('/').next().unwrap_or("");
            let host = if authority.starts_with('[') {
                authority
                    .split(']')
                    .next()
                    .unwrap_or("")
                    .trim_start_matches('[')
            } else {
                authority.split(':').next().unwrap_or("")
            };
            if matches!(host, "127.0.0.1" | "localhost" | "::1") {
                return true;
            }
        }
    }
    if let Some(csv) = extra_csv {
        for item in csv.split(',') {
            let allowed = item.trim().trim_end_matches('/').to_ascii_lowercase();
            if !allowed.is_empty() && allowed == lower {
                return true;
            }
        }
    }
    false
}

pub fn extract_query_param(raw_target: &str, name: &str) -> Option<String> {
    let (_, query) = raw_target.split_once('?')?;
    for pair in query.split('&') {
        if let Some((k, v)) = pair.split_once('=') {
            if k == name {
                return Some(v.trim().to_string());
            }
        }
    }
    None
}

pub fn authorize_ws_upgrade(
    configured_token: Option<&str>,
    raw_target: &str,
    headers: &HashMap<String, String>,
) -> bool {
    let Some(expected) = configured_token.map(str::trim).filter(|s| !s.is_empty()) else {
        return true;
    };
    let header_tok = extract_request_token(headers);
    if !header_tok.is_empty() && constant_time_eq(expected, &header_tok) {
        return true;
    }
    if let Some(query_tok) = extract_query_param(raw_target, "token") {
        if !query_tok.is_empty() && constant_time_eq(expected, &query_tok) {
            return true;
        }
    }
    false
}

#[derive(Debug, PartialEq, Eq)]
pub enum WsFrame {
    Text(String),
    Ping(Vec<u8>),
    Pong(Vec<u8>),
    Close,
}

pub fn read_ws_frame(reader: &mut impl Read) -> std::io::Result<Option<WsFrame>> {
    let mut head = [0u8; 2];
    match reader.read_exact(&mut head) {
        Ok(()) => {}
        Err(e) if e.kind() == std::io::ErrorKind::UnexpectedEof => return Ok(None),
        Err(e) => return Err(e),
    }

    let opcode = head[0] & 0x0F;
    let masked = (head[1] & 0x80) != 0;
    let mut len = (head[1] & 0x7F) as usize;

    if len == 126 {
        let mut ext = [0u8; 2];
        reader.read_exact(&mut ext)?;
        len = u16::from_be_bytes(ext) as usize;
    } else if len == 127 {
        let mut ext = [0u8; 8];
        reader.read_exact(&mut ext)?;
        let raw_len = u64::from_be_bytes(ext);
        if raw_len > MAX_WS_PAYLOAD as u64 {
            return Err(std::io::Error::new(
                std::io::ErrorKind::InvalidData,
                "WebSocket payload exceeds 64 KiB limit",
            ));
        }
        len = raw_len as usize;
    }

    if len > MAX_WS_PAYLOAD {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidData,
            "WebSocket payload exceeds 64 KiB limit",
        ));
    }

    let mask = if masked {
        let mut m = [0u8; 4];
        reader.read_exact(&mut m)?;
        Some(m)
    } else {
        None
    };

    let mut payload = vec![0u8; len];
    if len > 0 {
        reader.read_exact(&mut payload)?;
    }
    if let Some(m) = mask {
        for (i, b) in payload.iter_mut().enumerate() {
            *b ^= m[i % 4];
        }
    }

    match opcode {
        0x1 => {
            let text = String::from_utf8(payload).map_err(|_| {
                std::io::Error::new(std::io::ErrorKind::InvalidData, "Invalid UTF-8 WS text")
            })?;
            Ok(Some(WsFrame::Text(text)))
        }
        0x8 => Ok(Some(WsFrame::Close)),
        0x9 => Ok(Some(WsFrame::Ping(payload))),
        0xA => Ok(Some(WsFrame::Pong(payload))),
        _ => Ok(Some(WsFrame::Close)),
    }
}

pub fn write_ws_frame(writer: &mut impl Write, opcode: u8, payload: &[u8]) -> std::io::Result<()> {
    let mut frame = Vec::with_capacity(payload.len() + 10);
    frame.push(0x80 | (opcode & 0x0F));
    if payload.len() < 126 {
        frame.push(payload.len() as u8);
    } else if payload.len() <= u16::MAX as usize {
        frame.push(126);
        frame.extend_from_slice(&(payload.len() as u16).to_be_bytes());
    } else {
        frame.push(127);
        frame.extend_from_slice(&(payload.len() as u64).to_be_bytes());
    }
    frame.extend_from_slice(payload);
    writer.write_all(&frame)?;
    writer.flush()
}

pub fn send_ws_json(writer: &mut impl Write, value: &JsonValue) -> std::io::Result<()> {
    let text = value.to_json_string();
    write_ws_frame(writer, 0x1, text.as_bytes())
}

pub fn handle_ws_chat_session(
    reader: &mut BufReader<TcpStream>,
    writer: &mut TcpStream,
    sec_key: &str,
    session_id: String,
    upstream: Option<&LoopbackUpstream>,
) -> std::io::Result<()> {
    let accept = websocket_accept_key(sec_key);
    let handshake = format!(
        "HTTP/1.1 101 Switching Protocols\r\n\
Upgrade: websocket\r\n\
Connection: Upgrade\r\n\
Sec-WebSocket-Accept: {accept}\r\n\r\n"
    );
    writer.write_all(handshake.as_bytes())?;
    writer.flush()?;

    // Keep live sockets open longer than short HTTP calls
    let _ = writer.set_read_timeout(Some(Duration::from_secs(60)));
    let _ = writer.set_write_timeout(Some(Duration::from_secs(15)));

    let mut session_owner: Option<String> = None;

    while let Some(frame) = read_ws_frame(reader)? {
        match frame {
            WsFrame::Close => {
                let _ = write_ws_frame(writer, 0x8, &[]);
                break;
            }
            WsFrame::Ping(data) => {
                write_ws_frame(writer, 0xA, &data)?;
            }
            WsFrame::Pong(_) => {}
            WsFrame::Text(raw) => {
                let Ok(data) = parse_json(&raw) else {
                    send_ws_json(
                        writer,
                        &JsonValue::object([("error", JsonValue::from("Invalid JSON payload"))]),
                    )?;
                    continue;
                };

                let Some(upstream_client) = upstream else {
                    send_ws_json(
                        writer,
                        &JsonValue::object([("error", JsonValue::from("System not initialized"))]),
                    )?;
                    continue;
                };

                let user_id = data
                    .get("user_id")
                    .and_then(JsonValue::as_str)
                    .map(str::trim)
                    .unwrap_or("");
                let message = data
                    .get("message")
                    .and_then(JsonValue::as_str)
                    .map(str::trim)
                    .unwrap_or("");
                if user_id.is_empty() || message.is_empty() {
                    send_ws_json(
                        writer,
                        &JsonValue::object([(
                            "error",
                            JsonValue::from("Missing user_id or message"),
                        )]),
                    )?;
                    continue;
                }

                if let Some(ref pinned) = session_owner {
                    if pinned != user_id {
                        send_ws_json(
                            writer,
                            &JsonValue::object([(
                                "error",
                                JsonValue::from("A live session cannot change users"),
                            )]),
                        )?;
                        continue;
                    }
                } else {
                    session_owner = Some(user_id.to_string());
                }

                let want_stream = data
                    .get("stream")
                    .and_then(JsonValue::as_bool)
                    .unwrap_or(false);

                let forward_body = JsonValue::object([
                    ("user_id", JsonValue::from(user_id)),
                    ("message", JsonValue::from(message)),
                    ("stream", JsonValue::from(want_stream)),
                ])
                .to_json_string();

                if want_stream {
                    if let Err(err) = forward_sse_to_ws(
                        upstream_client,
                        forward_body.as_bytes(),
                        &session_id,
                        writer,
                    ) {
                        send_ws_json(
                            writer,
                            &JsonValue::object([("error", JsonValue::from(err))]),
                        )?;
                    }
                } else {
                    match upstream_client.forward_json(
                        "POST",
                        "/chat",
                        Some(forward_body.as_bytes()),
                        Duration::from_secs(60),
                    ) {
                        Ok(resp) if resp.status == 200 => {
                            if let Some(mut parsed) = LoopbackUpstream::parse_json_response(&resp) {
                                if let JsonValue::Object(ref mut map) = parsed {
                                    map.insert(
                                        "session_id".to_string(),
                                        JsonValue::from(session_id.as_str()),
                                    );
                                }
                                send_ws_json(writer, &parsed)?;
                            } else {
                                send_ws_json(
                                    writer,
                                    &JsonValue::object([(
                                        "error",
                                        JsonValue::from("Upstream returned invalid JSON"),
                                    )]),
                                )?;
                            }
                        }
                        Ok(resp) => {
                            send_ws_json(
                                writer,
                                &JsonValue::object([(
                                    "error",
                                    JsonValue::from(format!(
                                        "Upstream error (HTTP {})",
                                        resp.status
                                    )),
                                )]),
                            )?;
                        }
                        Err(err) => {
                            send_ws_json(
                                writer,
                                &JsonValue::object([("error", JsonValue::from(err))]),
                            )?;
                        }
                    }
                }
            }
        }
    }

    Ok(())
}

fn forward_sse_to_ws(
    upstream: &LoopbackUpstream,
    body: &[u8],
    session_id: &str,
    ws_writer: &mut TcpStream,
) -> Result<(), String> {
    let mut sock =
        TcpStream::connect(&upstream.host_port).map_err(|e| format!("upstream connect: {e}"))?;
    sock.set_read_timeout(Some(Duration::from_secs(60)))
        .map_err(|e| e.to_string())?;
    sock.set_write_timeout(Some(Duration::from_secs(5)))
        .map_err(|e| e.to_string())?;

    let full_path = format!("{}/chat/stream", upstream.base_path);
    let mut req = format!(
        "POST {full_path} HTTP/1.1\r\nHost: {}\r\nAccept: text/event-stream\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n",
        upstream.host_port,
        body.len()
    );
    if let Some(tok) = upstream.auth_token.as_deref().filter(|s| !s.is_empty()) {
        req.push_str(&format!("Authorization: Bearer {tok}\r\n"));
    }
    req.push_str("\r\n");
    sock.write_all(req.as_bytes())
        .and_then(|_| sock.write_all(body))
        .and_then(|_| sock.flush())
        .map_err(|e| format!("upstream stream write: {e}"))?;

    let mut reader = BufReader::new(sock);
    let mut status_line = String::new();
    reader
        .read_line(&mut status_line)
        .map_err(|e| format!("upstream stream status: {e}"))?;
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
        return Err(format!("upstream stream returned HTTP {status}"));
    }

    let mut current_event = String::new();
    loop {
        let mut line = String::new();
        let n = reader.read_line(&mut line).map_err(|e| e.to_string())?;
        if n == 0 {
            break;
        }
        let trimmed = line.trim();
        if let Some(ev) = trimmed.strip_prefix("event:") {
            current_event = ev.trim().to_string();
        } else if let Some(data_str) = trimmed.strip_prefix("data:") {
            let raw_json = data_str.trim();
            if let Ok(mut parsed) = parse_json(raw_json) {
                if let JsonValue::Object(ref mut map) = parsed {
                    if !current_event.is_empty() {
                        map.insert("type".to_string(), JsonValue::from(current_event.as_str()));
                    }
                    if current_event == "done" {
                        map.insert("session_id".to_string(), JsonValue::from(session_id));
                    }
                }
                send_ws_json(ws_writer, &parsed).map_err(|e| e.to_string())?;
            }
            current_event.clear();
        }
    }
    Ok(())
}
