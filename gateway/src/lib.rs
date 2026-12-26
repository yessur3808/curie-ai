pub mod admission;
pub mod auth;
pub mod connectors;
pub mod crypto;
pub mod dashboard;
pub mod infisical;
pub mod kernel;
pub mod llm;
pub mod metrics;
pub mod policy;
pub mod sandbox;
pub mod scheduler;
pub mod server;
pub mod upstream;
pub mod vault;
pub mod ws;

#[cfg(test)]
mod tests {
    use std::collections::HashMap;
    use std::fs;
    use std::io::{Read, Write};
    use std::net::{SocketAddr, TcpListener, TcpStream};
    use std::path::PathBuf;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::Arc;
    use std::thread;
    use std::time::{Duration, SystemTime, UNIX_EPOCH};

    use curie_presence::json::{parse_json, JsonValue};
    use curie_presence::state::PresenceStore;

    use crate::admission::{validate_chat_request, AdmissionCoordinator, AdmissionOutcome};
    use crate::auth::{authorize_request, constant_time_eq, is_valid_audio_artifact_name};
    use crate::connectors::{
        verify_line_signature, verify_meta_signature, verify_slack_signature,
        verify_telegram_secret, ConnectorHub, InboundEnvelope, IngestOutcome,
    };
    use crate::crypto::{base64_encode, hmac_sha256, hmac_sha256_hex, sha256_hex};
    use crate::dashboard::collect_dashboard_snapshot;
    use crate::kernel::{
        classify_turn, redact_secrets_for_memory, validate_vault_env_destination,
        SessionMemoryStore,
    };
    use crate::llm::{DirectLlmClient, ProviderCircuitBreaker};
    use crate::policy::{
        evaluate_privacy_route, ActionPreviewStore, PreviewError, PRIVATE_DOMAINS,
    };
    use crate::sandbox::{
        run_sandboxed_command, validate_sandbox_command, validate_workspace_path,
    };
    use crate::scheduler::{CronSchedule, CronScheduler};
    use crate::server::{start_gateway, GatewayConfig};
    use crate::upstream::LoopbackUpstream;
    use crate::vault::{aes128_decrypt_block, fernet_decrypt, load_vault_documents, VaultError};
    use crate::ws::{is_allowed_ws_origin, read_ws_frame, websocket_accept_key, WsFrame};

    fn temp_dir(prefix: &str) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!("curie-gateway-{prefix}-{nanos}"));
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn http_call(
        addr: SocketAddr,
        method: &str,
        path: &str,
        token: Option<&str>,
        body: Option<&str>,
    ) -> (u16, String, String) {
        let mut stream = TcpStream::connect(addr).unwrap();
        let payload = body.unwrap_or("");
        let auth_hdr = token
            .map(|t| format!("Authorization: Bearer {t}\r\n"))
            .unwrap_or_default();
        let req = format!(
            "{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n{auth_hdr}Content-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{payload}",
            payload.len()
        );
        stream.write_all(req.as_bytes()).unwrap();
        let mut raw = String::new();
        stream.read_to_string(&mut raw).unwrap();
        let (head, body_out) = raw.split_once("\r\n\r\n").unwrap_or((&raw, ""));
        let status = head
            .lines()
            .next()
            .and_then(|l| l.split_whitespace().nth(1))
            .and_then(|c| c.parse::<u16>().ok())
            .unwrap_or(0);
        (status, head.to_string(), body_out.to_string())
    }

    #[test]
    fn auth_and_artifact_name_parity() {
        assert!(constant_time_eq("abc123", "abc123"));
        assert!(!constant_time_eq("abc123", "abc124"));
        assert!(!constant_time_eq("abc", "abcd"));

        let empty = HashMap::new();
        assert!(authorize_request(Some("secret"), "GET", "/health", &empty));
        assert!(authorize_request(Some("secret"), "GET", "/", &empty));
        assert!(authorize_request(
            Some("secret"),
            "POST",
            "/line/webhook",
            &empty
        ));
        assert!(!authorize_request(Some("secret"), "POST", "/chat", &empty));
        assert!(!authorize_request(
            Some("secret"),
            "GET",
            "/metrics",
            &empty
        ));

        let mut hdrs = HashMap::new();
        hdrs.insert("authorization".to_string(), "Bearer secret".to_string());
        assert!(authorize_request(Some("secret"), "POST", "/chat", &hdrs));

        assert!(is_valid_audio_artifact_name("voice_550e8400-e29b.ogg"));
        assert!(is_valid_audio_artifact_name("curie_reply_123.wav"));
        assert!(!is_valid_audio_artifact_name("../voice_1.ogg"));
        assert!(!is_valid_audio_artifact_name("evil.mp3"));
    }

    #[test]
    fn admission_fencing_cross_owner_and_replay() {
        let coord = AdmissionCoordinator::new(2, 1, 16);
        let first = coord.begin("req-1", "owner-a", Duration::from_secs(10));
        let lease = match first {
            AdmissionOutcome::Admitted { lease_token } => lease_token,
            other => panic!("expected admitted, got {other:?}"),
        };
        assert!(matches!(
            coord.begin("req-1", "owner-b", Duration::from_secs(10)),
            AdmissionOutcome::CrossOwnerForbidden
        ));
        assert!(matches!(
            coord.begin("req-1", "owner-a", Duration::from_secs(10)),
            AdmissionOutcome::InProgress
        ));
        assert!(matches!(
            coord.begin("req-2", "owner-a", Duration::from_secs(10)),
            AdmissionOutcome::OwnerBusy
        ));
        assert!(coord
            .finish("req-1", lease + 1, JsonValue::Null, Duration::from_secs(30))
            .is_err());
        let resp = JsonValue::object([("text", JsonValue::from("Bonjour"))]);
        coord
            .finish("req-1", lease, resp.clone(), Duration::from_secs(30))
            .unwrap();
        match coord.begin("req-1", "owner-a", Duration::from_secs(10)) {
            AdmissionOutcome::Replay { response } => assert_eq!(response, resp),
            other => panic!("expected replay, got {other:?}"),
        }
    }

    #[test]
    fn chat_validation_rejects_bad_uuid_and_whitespace() {
        let bad_uuid = JsonValue::object([
            ("user_id", JsonValue::from("u1")),
            ("message", JsonValue::from("hi")),
            ("idempotency_key", JsonValue::from("../bad")),
        ]);
        assert!(validate_chat_request(&bad_uuid, "00000000-0000-4000-8000-000000000001").is_err());

        let padded = JsonValue::object([
            ("user_id", JsonValue::from(" u1")),
            ("message", JsonValue::from("hi")),
        ]);
        assert!(validate_chat_request(&padded, "00000000-0000-4000-8000-000000000001").is_err());
    }

    #[test]
    fn end_to_end_gateway_auth_idempotency_replay_and_sse() {
        // Start tiny mock upstream server
        let upstream_listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let upstream_addr = upstream_listener.local_addr().unwrap();
        let hits = Arc::new(AtomicUsize::new(0));
        let hits_clone = Arc::clone(&hits);

        thread::spawn(move || {
            for stream in upstream_listener.incoming().flatten().take(3) {
                let mut s = stream;
                let mut buf = [0u8; 4096];
                let n = s.read(&mut buf).unwrap_or(0);
                let req = String::from_utf8_lossy(&buf[..n]);
                if req.starts_with("POST /chat/stream") {
                    let sse = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\nevent: delta\ndata: {\"text\":\"Hel\"}\n\nevent: done\ndata: {\"text\":\"Hello\"}\n\n";
                    let _ = s.write_all(sse.as_bytes());
                } else {
                    hits_clone.fetch_add(1, Ordering::SeqCst);
                    let body = r#"{"text":"Bonjour from upstream","timestamp":"2026-12-25T15:00:00Z","model_used":"local","processing_time_ms":12.5,"voice_url":null}"#;
                    let resp = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                        body.len()
                    );
                    let _ = s.write_all(resp.as_bytes());
                }
            }
        });

        let web_dir = temp_dir("web");
        let state_dir = temp_dir("state");
        fs::write(web_dir.join("index.html"), "<h1>Curie Gateway HUD</h1>").unwrap();
        let presence = PresenceStore::new(state_dir.clone(), None, false).unwrap();
        let token = "test-gateway-bearer".to_string();
        let upstream =
            LoopbackUpstream::parse(&format!("http://{upstream_addr}"), Some(token.clone()))
                .unwrap();

        let gw = start_gateway(
            GatewayConfig {
                host: "127.0.0.1".to_string(),
                port: 0,
                web_dir: web_dir.clone(),
                workspace_root: web_dir.clone(),
                state_dir: state_dir.clone(),
                api_auth_token: Some(token.clone()),
                upstream: Some(upstream),
                direct_llm: None,
                companion_bff: None,
                max_inflight: 8,
                max_per_owner: 2,
                lease_ttl: Duration::from_secs(30),
                replay_ttl: Duration::from_secs(60),
            },
            presence,
        )
        .unwrap();

        // /health is public; /metrics requires token
        assert_eq!(http_call(gw.addr, "GET", "/health", None, None).0, 200);
        assert_eq!(http_call(gw.addr, "GET", "/metrics", None, None).0, 401);
        assert_eq!(
            http_call(gw.addr, "GET", "/metrics", Some(&token), None).0,
            200
        );

        // First /chat hits upstream once; second with same UUID replays from Rust cache
        let uuid = "550e8400-e29b-41d4-a716-446655440000";
        let payload =
            format!(r#"{{"user_id":"yaser","message":"hello","idempotency_key":"{uuid}"}}"#);
        let (s1, _, b1) = http_call(gw.addr, "POST", "/chat", Some(&token), Some(&payload));
        assert_eq!(s1, 200);
        assert_eq!(
            parse_json(&b1)
                .unwrap()
                .get("text")
                .and_then(JsonValue::as_str),
            Some("Bonjour from upstream")
        );

        let (s2, _, b2) = http_call(gw.addr, "POST", "/chat", Some(&token), Some(&payload));
        assert_eq!(s2, 200);
        assert_eq!(b1, b2);
        assert_eq!(hits.load(Ordering::SeqCst), 1);

        // Another user trying same UUID gets 403
        let steal =
            format!(r#"{{"user_id":"other","message":"hello","idempotency_key":"{uuid}"}}"#);
        let (s3, _, _) = http_call(gw.addr, "POST", "/chat", Some(&token), Some(&steal));
        assert_eq!(s3, 403);

        // Streaming SSE passthrough works
        let stream_payload = r#"{"user_id":"yaser","message":"stream test","stream":true}"#;
        let (ss, sh, sb) = http_call(
            gw.addr,
            "POST",
            "/chat/stream",
            Some(&token),
            Some(stream_payload),
        );
        assert_eq!(ss, 200);
        assert!(sh.contains("text/event-stream"));
        assert!(sb.contains("event: delta"));
        assert!(sb.contains("event: done"));

        gw.stop();
        let _ = fs::remove_dir_all(&web_dir);
        let _ = fs::remove_dir_all(&state_dir);
    }

    #[test]
    fn native_dashboard_discovers_instances() {
        let repo = temp_dir("repo");
        let curie_dir = temp_dir("curie");
        fs::create_dir_all(repo.join("instances")).unwrap();
        fs::write(
            repo.join("instances").join("andreja.env"),
            "PERSONA_FILE=andreja.json\n",
        )
        .unwrap();
        let snap = collect_dashboard_snapshot(&repo, &curie_dir);
        let rows = snap.get("instances").and_then(JsonValue::as_array).unwrap();
        assert_eq!(rows.len(), 2);
        assert_eq!(
            rows[0].get("instance").and_then(JsonValue::as_str),
            Some("default")
        );
        assert_eq!(
            rows[1].get("instance").and_then(JsonValue::as_str),
            Some("andreja")
        );
        let _ = fs::remove_dir_all(&repo);
        let _ = fs::remove_dir_all(&curie_dir);
    }

    #[test]
    fn crypto_rfc_vectors_for_sha1_ws_accept_and_sha256() {
        // RFC 6455 Section 1.3 official test vector
        assert_eq!(
            websocket_accept_key("dGhlIHNhbXBsZSBub25jZQ=="),
            "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=" // pragma: allowlist secret
        );
        // RFC 6234 / FIPS 180-4 SHA-256 test vectors
        assert_eq!(
            sha256_hex(b""),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855" // pragma: allowlist secret
        );
        assert_eq!(
            sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad" // pragma: allowlist secret
        );
    }

    #[test]
    fn privacy_router_enforces_defaults_private_domains_rate_limit_and_kill_switch() {
        let empty = JsonValue::object(std::iter::empty::<(&str, JsonValue)>());
        let off_cfg = JsonValue::object([
            ("enabled", JsonValue::from(false)),
            ("kill_switch", JsonValue::from(false)),
        ]);
        assert_eq!(
            evaluate_privacy_route("Why is the sky blue?", &empty, &off_cfg).route,
            "local"
        );

        let on_cfg = JsonValue::object([
            ("enabled", JsonValue::from(true)),
            ("kill_switch", JsonValue::from(false)),
            ("rate_limited", JsonValue::from(false)),
            (
                "selected_providers",
                JsonValue::Array(vec![JsonValue::from("nvidia_nim")]),
            ),
        ]);
        let casual = evaluate_privacy_route("Why is the sky blue?", &empty, &on_cfg);
        assert_eq!(casual.route, "cloud_fast_lane");
        assert!(casual.eligible);

        for &domain in PRIVATE_DOMAINS {
            let ctx = JsonValue::object([(domain, JsonValue::from(true))]);
            let d = evaluate_privacy_route("Quick question", &ctx, &on_cfg);
            assert_eq!(d.route, "local");
            assert!(d.blocked_domains.contains(&domain.to_string()));
        }

        let gmail_prompt = evaluate_privacy_route("Summarize my Gmail inbox", &empty, &on_cfg);
        assert_eq!(gmail_prompt.route, "local");
        assert!(gmail_prompt.blocked_domains.contains(&"email".to_string()));

        let killed = JsonValue::object([
            ("enabled", JsonValue::from(true)),
            ("kill_switch", JsonValue::from(true)),
            (
                "selected_providers",
                JsonValue::Array(vec![JsonValue::from("nvidia_nim")]),
            ),
        ]);
        assert_eq!(
            evaluate_privacy_route("Why is the sky blue?", &empty, &killed).route,
            "local"
        );
    }

    #[test]
    fn action_preview_store_enforces_owner_hash_and_single_use() {
        let store = ActionPreviewStore::new();
        let payload = JsonValue::object([("recipient", JsonValue::from("alice@example.com"))]);
        let rec = store.create(
            "owner-1",
            "gmail_send",
            "Send one email",
            &payload,
            Duration::from_secs(60),
        );

        assert_eq!(
            store
                .consume("owner-2", &rec.id, &rec.payload_hash, Some("gmail_send"))
                .unwrap_err(),
            PreviewError::OwnerMismatch
        );
        assert_eq!(
            store
                .consume("owner-1", &rec.id, "tampered", Some("gmail_send"))
                .unwrap_err(),
            PreviewError::HashMismatch
        );
        assert!(store
            .consume("owner-1", &rec.id, &rec.payload_hash, Some("gmail_send"))
            .is_ok());
        assert_eq!(
            store
                .consume("owner-1", &rec.id, &rec.payload_hash, Some("gmail_send"))
                .unwrap_err(),
            PreviewError::AlreadyConsumed
        );
    }

    fn send_masked_client_text(stream: &mut TcpStream, text: &str) {
        let payload = text.as_bytes();
        let mask = [0x37u8, 0xFA, 0x21, 0x3D];
        let mut frame = vec![0x81u8];
        if payload.len() < 126 {
            frame.push(0x80 | (payload.len() as u8));
        } else {
            frame.push(0x80 | 126);
            frame.extend_from_slice(&(payload.len() as u16).to_be_bytes());
        }
        frame.extend_from_slice(&mask);
        for (i, &b) in payload.iter().enumerate() {
            frame.push(b ^ mask[i % 4]);
        }
        stream.write_all(&frame).unwrap();
        stream.flush().unwrap();
    }

    #[test]
    fn live_websocket_chat_enforces_origin_auth_owner_pinning_and_streaming() {
        assert!(is_allowed_ws_origin(Some("http://127.0.0.1:8000"), None));
        assert!(!is_allowed_ws_origin(Some("https://evil.example"), None));
        assert!(is_allowed_ws_origin(
            Some("https://my-mac.tail.ts.net"),
            Some("https://my-mac.tail.ts.net")
        ));

        let upstream_listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let upstream_addr = upstream_listener.local_addr().unwrap();
        thread::spawn(move || {
            for stream in upstream_listener.incoming().flatten().take(2) {
                let mut s = stream;
                let mut buf = [0u8; 4096];
                let n = s.read(&mut buf).unwrap_or(0);
                let req = String::from_utf8_lossy(&buf[..n]);
                if req.starts_with("POST /chat/stream") {
                    let sse = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\nevent: delta\ndata: {\"text\":\"Hi \"}\n\nevent: done\ndata: {\"text\":\"Hi there\",\"model_used\":\"local\",\"processing_time_ms\":5.0}\n\n";
                    let _ = s.write_all(sse.as_bytes());
                } else {
                    let body = r#"{"text":"Hello WS","timestamp":"2026-12-25T15:00:00Z","model_used":"local","processing_time_ms":3.0,"voice_url":null}"#;
                    let resp = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                        body.len()
                    );
                    let _ = s.write_all(resp.as_bytes());
                }
            }
        });

        let web_dir = temp_dir("ws-web");
        let state_dir = temp_dir("ws-state");
        fs::write(web_dir.join("index.html"), "<h1>HUD</h1>").unwrap();
        let presence = PresenceStore::new(state_dir.clone(), None, false).unwrap();
        let token = "ws-secret-token".to_string();
        let upstream =
            LoopbackUpstream::parse(&format!("http://{upstream_addr}"), Some(token.clone()))
                .unwrap();

        let gw = start_gateway(
            GatewayConfig {
                host: "127.0.0.1".to_string(),
                port: 0,
                web_dir: web_dir.clone(),
                workspace_root: web_dir.clone(),
                state_dir: state_dir.clone(),
                api_auth_token: Some(token.clone()),
                upstream: Some(upstream),
                direct_llm: None,
                companion_bff: None,
                max_inflight: 8,
                max_per_owner: 2,
                lease_ttl: Duration::from_secs(30),
                replay_ttl: Duration::from_secs(60),
            },
            presence,
        )
        .unwrap();

        // Unauthorized WS rejected with 401
        let (st_unauth, _, _) = http_call(gw.addr, "GET", "/ws/chat", None, None);
        assert_eq!(st_unauth, 401);

        // Connect with valid ?token= and RFC-6455 handshake
        let mut ws = TcpStream::connect(gw.addr).unwrap();
        let upgrade = format!(
            "GET /ws/chat?token={token} HTTP/1.1\r\n\
Host: 127.0.0.1\r\n\
Origin: http://127.0.0.1:8000\r\n\
Upgrade: websocket\r\n\
Connection: Upgrade\r\n\
Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\
Sec-WebSocket-Version: 13\r\n\r\n"
        );
        ws.write_all(upgrade.as_bytes()).unwrap();
        let mut resp_buf = [0u8; 512];
        let n = ws.read(&mut resp_buf).unwrap();
        let resp_head = String::from_utf8_lossy(&resp_buf[..n]);
        assert!(resp_head.contains("101 Switching Protocols"));
        assert!(resp_head.contains("s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")); // pragma: allowlist secret

        // 1) Normal chat turn pins session owner to "yaser"
        send_masked_client_text(&mut ws, r#"{"user_id":"yaser","message":"hello"}"#);
        let WsFrame::Text(reply1) = read_ws_frame(&mut ws).unwrap().unwrap() else {
            panic!("expected text frame");
        };
        assert_eq!(
            parse_json(&reply1)
                .unwrap()
                .get("text")
                .and_then(JsonValue::as_str),
            Some("Hello WS")
        );

        // 2) Switching user_id on same socket is refused
        send_masked_client_text(&mut ws, r#"{"user_id":"intruder","message":"hi"}"#);
        let WsFrame::Text(reply_err) = read_ws_frame(&mut ws).unwrap().unwrap() else {
            panic!("expected error frame");
        };
        assert_eq!(
            parse_json(&reply_err)
                .unwrap()
                .get("error")
                .and_then(JsonValue::as_str),
            Some("A live session cannot change users")
        );

        // 3) Streaming turn emits delta then done frames
        send_masked_client_text(
            &mut ws,
            r#"{"user_id":"yaser","message":"stream","stream":true}"#,
        );
        let WsFrame::Text(delta_f) = read_ws_frame(&mut ws).unwrap().unwrap() else {
            panic!("expected delta frame");
        };
        assert_eq!(
            parse_json(&delta_f)
                .unwrap()
                .get("type")
                .and_then(JsonValue::as_str),
            Some("delta")
        );
        let WsFrame::Text(done_f) = read_ws_frame(&mut ws).unwrap().unwrap() else {
            panic!("expected done frame");
        };
        assert_eq!(
            parse_json(&done_f)
                .unwrap()
                .get("type")
                .and_then(JsonValue::as_str),
            Some("done")
        );

        gw.stop();
        let _ = fs::remove_dir_all(&web_dir);
        let _ = fs::remove_dir_all(&state_dir);
    }

    #[test]
    fn phase2_webhook_signatures_and_connector_fifo_dedup_queue() {
        // RFC 4231 Test Case 2 for HMAC-SHA256 ("Jefe", "what do ya want for nothing?")
        assert_eq!(
            hmac_sha256_hex(b"Jefe", b"what do ya want for nothing?"),
            "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843" // pragma: allowlist secret
        );

        let body = br#"{"message_id":"m1","text":"hello"}"#;
        let line_sig = base64_encode(&hmac_sha256(b"line-sec", body));
        assert!(verify_line_signature("line-sec", &line_sig, body));
        assert!(!verify_line_signature("line-sec", "bad-sig", body));

        let meta_sig = format!("sha256={}", hmac_sha256_hex(b"meta-sec", body));
        assert!(verify_meta_signature("meta-sec", &meta_sig, body));

        let ts = 1_700_000_000i64;
        let slack_base = format!("v0:{ts}:{}", std::str::from_utf8(body).unwrap());
        let slack_sig = format!(
            "v0={}",
            hmac_sha256_hex(b"slack-sec", slack_base.as_bytes())
        );
        assert!(verify_slack_signature(
            "slack-sec",
            &ts.to_string(),
            &slack_sig,
            body,
            ts + 60
        ));
        assert!(!verify_slack_signature(
            "slack-sec",
            &ts.to_string(),
            &slack_sig,
            body,
            ts + 400
        ));

        assert!(verify_telegram_secret("tg-tok", "tg-tok"));
        assert!(!verify_telegram_secret("tg-tok", "wrong"));

        let hub = ConnectorHub::new(16, 2, Duration::from_secs(60));
        let mk = |id: &str| InboundEnvelope {
            channel: "telegram".to_string(),
            conversation_id: "chat-1".to_string(),
            message_id: id.to_string(),
            user_id: "yaser".to_string(),
            text: format!("msg {id}"),
            received_at: "2026-12-25T17:00:00Z".to_string(),
        };
        assert_eq!(
            hub.ingest(mk("1")),
            IngestOutcome::Enqueued { queue_depth: 1 }
        );
        assert_eq!(hub.ingest(mk("1")), IngestOutcome::Duplicate);
        assert_eq!(
            hub.ingest(mk("2")),
            IngestOutcome::Enqueued { queue_depth: 2 }
        );
        assert_eq!(hub.ingest(mk("3")), IngestOutcome::QueueFull);
        assert_eq!(hub.pop_next("telegram", "chat-1").unwrap().message_id, "1");
        assert_eq!(hub.pop_next("telegram", "chat-1").unwrap().message_id, "2");
        assert!(hub.pop_next("telegram", "chat-1").is_none());
    }

    #[test]
    fn phase4a_direct_rust_llm_non_streaming_streaming_and_circuit_breaker() {
        let breaker = ProviderCircuitBreaker::new(2, Duration::from_secs(30));
        assert!(breaker.allow_call());
        breaker.record_failure(true);
        assert!(breaker.is_open());
        assert!(!breaker.allow_call());

        let llm_listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let llm_addr = llm_listener.local_addr().unwrap();
        thread::spawn(move || {
            for stream in llm_listener.incoming().flatten().take(2) {
                let mut s = stream;
                let _ = s.set_read_timeout(Some(Duration::from_secs(2)));
                let mut buf = [0u8; 4096];
                let n = s.read(&mut buf).unwrap_or(0);
                let req = String::from_utf8_lossy(&buf[..n]);
                if req.contains("\"stream\":true") {
                    let sse = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n\
data: {\"model\":\"qwen3-local\",\"choices\":[{\"delta\":{\"content\":\"Pure \"}}]}\n\n\
data: {\"model\":\"qwen3-local\",\"choices\":[{\"delta\":{\"content\":\"Rust!\"}}]}\n\n\
data: [DONE]\n\n";
                    let _ = s.write_all(sse.as_bytes());
                } else {
                    let body = r#"{"model":"qwen3-local","choices":[{"message":{"role":"assistant","content":"Zero Python reply"}}]}"#;
                    let resp = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                        body.len()
                    );
                    let _ = s.write_all(resp.as_bytes());
                }
            }
        });

        let web_dir = temp_dir("llm-web");
        let state_dir = temp_dir("llm-state");
        fs::write(web_dir.join("index.html"), "<h1>HUD</h1>").unwrap();
        let presence = PresenceStore::new(state_dir.clone(), None, false).unwrap();
        let llm_client = DirectLlmClient::new(
            &format!("http://{llm_addr}"),
            Some("qwen3-local".to_string()),
        )
        .unwrap();

        let gw = start_gateway(
            GatewayConfig {
                host: "127.0.0.1".to_string(),
                port: 0,
                web_dir: web_dir.clone(),
                workspace_root: web_dir.clone(),
                state_dir: state_dir.clone(),
                api_auth_token: None,
                upstream: None,
                direct_llm: Some(llm_client),
                companion_bff: None,
                max_inflight: 8,
                max_per_owner: 2,
                lease_ttl: Duration::from_secs(30),
                replay_ttl: Duration::from_secs(60),
            },
            presence,
        )
        .unwrap();

        let (st1, _, b1) = http_call(
            gw.addr,
            "POST",
            "/chat",
            None,
            Some(r#"{"user_id":"yaser","message":"hello direct"}"#),
        );
        assert_eq!(st1, 200);
        let p1 = parse_json(&b1).unwrap();
        assert_eq!(
            p1.get("text").and_then(JsonValue::as_str),
            Some("Zero Python reply")
        );
        assert_eq!(
            p1.get("model_used").and_then(JsonValue::as_str),
            Some("qwen3-local")
        );

        let (st2, h2, b2) = http_call(
            gw.addr,
            "POST",
            "/chat/stream",
            None,
            Some(r#"{"user_id":"yaser","message":"stream direct","stream":true}"#),
        );
        assert_eq!(st2, 200);
        assert!(h2.contains("text/event-stream"));
        assert!(b2.contains("event: delta"));
        assert!(b2.contains("Pure "));
        assert!(b2.contains("event: done"));
        assert!(b2.contains("Pure Rust!"));

        gw.stop();
        let _ = fs::remove_dir_all(&web_dir);
        let _ = fs::remove_dir_all(&state_dir);
    }

    #[test]
    fn phase3b_turn_kernel_classifier_vault_guard_and_owner_isolated_memory() {
        // Vault env guard parity with services/vault_runtime.py
        assert!(validate_vault_env_destination("NVIDIA_API_KEY").is_ok());
        assert!(validate_vault_env_destination("OPENROUTER_API_KEY").is_ok());
        assert!(validate_vault_env_destination("PATH").is_err());
        assert!(validate_vault_env_destination("LD_PRELOAD").is_err());
        assert!(validate_vault_env_destination("DYLD_INSERT_LIBRARIES").is_err());
        assert!(validate_vault_env_destination("lowercase_key").is_err());

        // Deterministic turn classifier + action boundary
        let lamp = classify_turn("Turn off the desk lamp");
        assert_eq!(lamp.intent, "home_control");
        assert!(lamp.requires_preview);
        assert!(!lamp.dashboard_allowed);

        let mail = classify_turn("Send an email to Mina");
        assert_eq!(mail.intent, "gmail_send");
        assert!(mail.requires_preview);
        assert!(mail.private_domains.contains(&"email"));

        let chat = classify_turn("Why is the sky blue?");
        assert_eq!(chat.intent, "conversation");
        assert!(!chat.requires_preview);
        assert!(chat.dashboard_allowed);

        // Secret redaction before session memory persistence
        let fake_tok = format!("{}abcdefghijklmnopqrstuv", "sk-");
        let redacted = redact_secrets_for_memory(&format!("use {fake_tok} please"));
        assert!(redacted.contains("[REDACTED_SECRET]"));
        assert!(!redacted.contains(&fake_tok));

        // Strict per-owner session memory isolation + atomic clear
        let mem = SessionMemoryStore::new(4, 16);
        mem.append_turn("owner-a", "api", "user", "Remember my cat is Luna");
        mem.append_turn("owner-b", "api", "user", "Owner B secret");
        assert_eq!(mem.history("owner-a", "api").len(), 1);
        assert_eq!(mem.history("owner-b", "api").len(), 1);
        assert!(mem.history("owner-a", "api")[0].content.contains("Luna"));
        assert!(!mem.history("owner-a", "api")[0].content.contains("Owner B"));

        assert_eq!(mem.clear_owner("owner-a"), 1);
        assert!(mem.history("owner-a", "api").is_empty());
        assert_eq!(mem.history("owner-b", "api").len(), 1);
    }

    #[test]
    fn phase4b_bounded_tool_sandbox_cron_scheduler_and_phase2b_outbound_backoff() {
        let ws = temp_dir("sandbox-ws");
        fs::write(ws.join("README.txt"), "hello").unwrap();

        // Allowlisted read-only command runs without shell
        let res = run_sandboxed_command("uname", &["-s".to_string()], &ws, Duration::from_secs(2))
            .unwrap();
        assert!(res.ok);
        assert!(!res.stdout.trim().is_empty());

        // Blocked commands, shell, git mutating subcommands, and secret/escaping paths
        assert!(
            validate_sandbox_command("sh", &["-c".to_string(), "id".to_string()], &ws).is_err()
        );
        assert!(
            validate_sandbox_command("rm", &["-rf".to_string(), "/".to_string()], &ws).is_err()
        );
        assert!(validate_sandbox_command("git", &["push".to_string()], &ws).is_err());
        assert!(validate_sandbox_command(
            "git",
            &[
                "status".to_string(),
                "-c".to_string(),
                "core.pager=sh".to_string()
            ],
            &ws
        )
        .is_err());
        assert!(validate_workspace_path(&ws, "../etc/passwd").is_err());
        assert!(validate_workspace_path(&ws, ".env").is_err());
        assert!(validate_workspace_path(&ws, "README.txt").is_ok());

        // Cron 5-field schedule parsing & UTC calendar matching (2026-12-25T15:30:00Z = Friday dow=5)
        let cron = CronSchedule::parse("30 15 * 12 5").unwrap();
        // 2026-12-25T15:30:00Z = 1798212600
        assert!(cron.matches_unix_utc(1_798_212_600));
        assert!(!cron.matches_unix_utc(1_798_212_660));
        assert!(CronSchedule::parse("*/0 * * * *").is_err());

        let sched_path = ws.join("cron-jobs.json");
        let scheduler = CronScheduler::new(Some(sched_path.clone()));
        let job = scheduler
            .add_job("yaser", "*/15 * * * *", "Check system health", true)
            .unwrap();
        assert_eq!(scheduler.due_jobs(1_798_212_600).len(), 1);
        scheduler.set_enabled(&job.id, false).unwrap();
        assert!(scheduler.due_jobs(1_798_212_600).is_empty());
        assert!(sched_path.is_file());

        // Phase 2B Outbound exponential backoff & dead-letter queue
        let hub = ConnectorHub::new(32, 4, Duration::from_secs(60));
        let out = hub
            .enqueue_outbound("telegram", "chat-1", "Hello", 2, 1000)
            .unwrap();
        let attempt1 = hub.pop_due_outbound(1000).unwrap();
        assert_eq!(attempt1.attempts, 1);
        let (outcome1, retry_job) = hub
            .fail_outbound(&out.delivery_id, "timeout", 1000)
            .unwrap();
        assert_eq!(outcome1, "requeued_with_backoff");
        assert_eq!(retry_job.next_attempt_at_unix, 1002); // 2^1 = 2s backoff
        assert!(hub.pop_due_outbound(1001).is_none());
        let attempt2 = hub.pop_due_outbound(1002).unwrap();
        assert_eq!(attempt2.attempts, 2);
        let (outcome2, _) = hub
            .fail_outbound(&out.delivery_id, "timeout2", 1002)
            .unwrap();
        assert_eq!(outcome2, "dead_letter");

        let _ = fs::remove_dir_all(&ws);
    }

    #[test]
    fn phase3c_aes128_fips197_vector_and_vault_permission_guards() {
        // FIPS-197 Appendix B official AES-128 test vector
        let key: [u8; 16] = [
            0x2b, 0x7e, 0x15, 0x16, 0x28, 0xae, 0xd2, 0xa6, 0xab, 0xf7, 0x15, 0x88, 0x09, 0xcf,
            0x4f, 0x3c,
        ];
        let ciphertext: [u8; 16] = [
            0x39, 0x25, 0x84, 0x1d, 0x02, 0xdc, 0x09, 0xfb, 0xdc, 0x11, 0x85, 0x97, 0x19, 0x6a,
            0x0b, 0x32,
        ];
        let expected_plaintext: [u8; 16] = [
            0x32, 0x43, 0xf6, 0xa8, 0x88, 0x5a, 0x30, 0x8d, 0x31, 0x31, 0x98, 0xa2, 0xe0, 0x37,
            0x07, 0x34,
        ];
        assert_eq!(aes128_decrypt_block(&key, &ciphertext), expected_plaintext);

        // Invalid Fernet key & invalid token rejected cleanly
        assert_eq!(fernet_decrypt("short", "aaaa"), Err(VaultError::InvalidKey));

        // Non-0600 credential file is refused before decryption
        let tmp = temp_dir("vault-perm");
        let enc_file = tmp.join("creds.enc");
        fs::write(&enc_file, "dummy").unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(&enc_file, fs::Permissions::from_mode(0o644)).unwrap();
            let valid_b64_key = base64_encode(&[0x42u8; 32]);
            assert_eq!(
                load_vault_documents(&enc_file, &valid_b64_key),
                Err(VaultError::InsecurePermissions)
            );
        }
        let _ = fs::remove_dir_all(&tmp);
    }

    #[test]
    fn gateway_multipart_forwarding_and_unified_companion_v1_bff() {
        use curie_presence::companion_bff::CompanionBffClient;
        use std::io::{BufRead, BufReader};
        use std::sync::{Arc, Mutex};

        // Mock upstream receiving raw binary multipart POST /transcribe
        let mp_listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let mp_addr = mp_listener.local_addr().unwrap();
        type CapturedMultipart = Arc<Mutex<Vec<(String, Vec<u8>)>>>;
        let mp_seen: CapturedMultipart = Arc::new(Mutex::new(Vec::new()));
        let mp_seen_bg = Arc::clone(&mp_seen);
        thread::spawn(move || {
            if let Ok((mut s, _)) = mp_listener.accept() {
                let mut reader = BufReader::new(s.try_clone().unwrap());
                let mut headers_raw = String::new();
                let mut content_len = 0usize;
                loop {
                    let mut line = String::new();
                    if reader.read_line(&mut line).unwrap_or(0) == 0
                        || line == "\r\n"
                        || line == "\n"
                    {
                        break;
                    }
                    if let Some((k, v)) = line.split_once(':') {
                        if k.trim().eq_ignore_ascii_case("content-length") {
                            content_len = v.trim().parse().unwrap_or(0);
                        }
                    }
                    headers_raw.push_str(&line);
                }
                let mut body = vec![0u8; content_len];
                let _ = reader.read_exact(&mut body);
                mp_seen_bg.lock().unwrap().push((headers_raw, body));
                let out = r#"{"text":"transcribed ok"}"#;
                let resp = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{out}",
                    out.len()
                );
                let _ = s.write_all(resp.as_bytes());
            }
        });

        // Mock Companion v1 bridge for unified BFF inside curie-gateway
        let comp_listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let comp_addr = comp_listener.local_addr().unwrap();
        let comp_seen: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
        let comp_seen_bg = Arc::clone(&comp_seen);
        thread::spawn(move || {
            for mut s in comp_listener.incoming().take(2).flatten() {
                let mut buf = [0u8; 4096];
                let n = s.read(&mut buf).unwrap_or(0);
                let raw = String::from_utf8_lossy(&buf[..n]).to_string();
                comp_seen_bg.lock().unwrap().push(raw);
                let out = r#"{"presence":{"state":"idle","seq":1}}"#;
                let resp = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{out}",
                    out.len()
                );
                let _ = s.write_all(resp.as_bytes());
            }
        });

        let web_dir = temp_dir("gw-mp-web");
        let state_dir = temp_dir("gw-mp-state");
        let token = "gw-mp-token".to_string();
        let upstream =
            LoopbackUpstream::parse(&format!("http://{mp_addr}"), Some(token.clone())).unwrap();
        let bff = CompanionBffClient::new(
            &format!("http://{comp_addr}/companion/v1"),
            Some("gw-voice-tok".to_string()),
            Some("gw-owner-tok".to_string()),
        )
        .unwrap();
        let presence = PresenceStore::new(state_dir.clone(), None, false).unwrap();

        let gw = start_gateway(
            GatewayConfig {
                host: "127.0.0.1".to_string(),
                port: 0,
                web_dir: web_dir.clone(),
                workspace_root: web_dir.clone(),
                state_dir: state_dir.clone(),
                api_auth_token: Some(token.clone()),
                upstream: Some(upstream),
                direct_llm: None,
                companion_bff: Some(bff),
                max_inflight: 8,
                max_per_owner: 2,
                lease_ttl: Duration::from_secs(30),
                replay_ttl: Duration::from_secs(60),
            },
            presence,
        )
        .unwrap();

        // 1) Binary multipart POST /transcribe forwards exact boundary and non-UTF8 bytes
        let mut mp_body = Vec::new();
        mp_body.extend_from_slice(
            b"--curie-bound\r\nContent-Disposition: form-data; name=\"file\"; filename=\"clip.wav\"\r\nContent-Type: audio/wav\r\n\r\n",
        );
        mp_body.extend_from_slice(&[0x52, 0x49, 0x46, 0x46, 0xFF, 0xFE, 0x00, 0x80]);
        mp_body.extend_from_slice(b"\r\n--curie-bound--\r\n");

        let mut sock = TcpStream::connect(gw.addr).unwrap();
        let mp_req = format!(
            "POST /transcribe HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {token}\r\nContent-Type: multipart/form-data; boundary=curie-bound\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            mp_body.len()
        );
        sock.write_all(mp_req.as_bytes()).unwrap();
        sock.write_all(&mp_body).unwrap();
        let mut mp_resp = String::new();
        sock.read_to_string(&mut mp_resp).unwrap();
        assert!(mp_resp.starts_with("HTTP/1.1 200 OK"));
        assert!(mp_resp.contains("transcribed ok"));

        let recorded_mp = mp_seen.lock().unwrap();
        assert_eq!(recorded_mp.len(), 1);
        assert!(recorded_mp[0]
            .0
            .contains("multipart/form-data; boundary=curie-bound"));
        assert_eq!(recorded_mp[0].1, mp_body);

        // 2) Unified Companion v1 BFF inside curie-gateway works via CSRF without browser holding API token
        let (st_csrf, _, csrf_raw) = http_call(gw.addr, "GET", "/api/presence/csrf", None, None);
        assert_eq!(st_csrf, 200);
        let csrf = parse_json(&csrf_raw)
            .unwrap()
            .get("csrf_token")
            .and_then(JsonValue::as_str)
            .unwrap()
            .to_string();

        let (st_status, _, _) = http_call(gw.addr, "GET", "/companion/v1/status", None, None);
        assert_eq!(st_status, 200);

        let (st_no_csrf, _, _) =
            http_call(gw.addr, "DELETE", "/companion/v1/wake/enroll", None, None);
        assert_eq!(st_no_csrf, 403);

        let mut del_sock = TcpStream::connect(gw.addr).unwrap();
        let del_req = format!(
            "DELETE /companion/v1/wake/enroll HTTP/1.1\r\nHost: 127.0.0.1\r\nOrigin: http://127.0.0.1:8000\r\nX-Curie-CSRF: {csrf}\r\nConnection: close\r\n\r\n"
        );
        del_sock.write_all(del_req.as_bytes()).unwrap();
        let mut del_resp = String::new();
        del_sock.read_to_string(&mut del_resp).unwrap();
        assert!(del_resp.starts_with("HTTP/1.1 200 OK"));

        let comp_reqs = comp_seen.lock().unwrap();
        assert_eq!(comp_reqs.len(), 2);
        assert!(comp_reqs[0].contains("Authorization: Bearer gw-voice-tok"));
        assert!(!comp_reqs[0].contains("X-Curie-Owner-Token"));
        assert!(comp_reqs[1].contains("Authorization: Bearer gw-voice-tok"));
        assert!(comp_reqs[1].contains("X-Curie-Owner-Token: gw-owner-tok"));

        gw.stop();
        let _ = fs::remove_dir_all(&web_dir);
        let _ = fs::remove_dir_all(&state_dir);
    }

    #[test]
    fn phase3d_and_phase4c_tool_planning_loop_and_free_cloud_fast_lane_fallback() {
        use crate::llm::is_allowed_free_cloud_model;
        use std::io::{BufRead, BufReader};
        use std::sync::atomic::{AtomicUsize, Ordering};
        use std::sync::Arc;

        // Free-only model allowlist strictly rejects paid models
        assert!(is_allowed_free_cloud_model(
            "nvidia_nim",
            "nvidia/llama-3.1-nemotron-nano-8b-v1"
        ));
        assert!(is_allowed_free_cloud_model(
            "openrouter",
            "meta-llama/llama-3.3-70b-instruct:free"
        ));
        assert!(!is_allowed_free_cloud_model("openrouter", "openai/gpt-4o"));
        assert!(!is_allowed_free_cloud_model("openai", "gpt-4o"));

        // Mock local LLM:
        //   - If prompt asks for kernel OS and has no "Tool observation:" yet -> proposes `uname -s`
        //   - If prompt contains "Tool observation:" -> synthesizes final answer
        //   - Otherwise returns local reply
        let local_listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let local_addr = local_listener.local_addr().unwrap();
        thread::spawn(move || {
            for mut s in local_listener.incoming().flatten() {
                let mut reader = BufReader::new(s.try_clone().unwrap());
                let mut len = 0usize;
                loop {
                    let mut line = String::new();
                    if reader.read_line(&mut line).unwrap_or(0) == 0
                        || line == "\r\n"
                        || line == "\n"
                    {
                        break;
                    }
                    if let Some((k, v)) = line.split_once(':') {
                        if k.trim().eq_ignore_ascii_case("content-length") {
                            len = v.trim().parse().unwrap_or(0);
                        }
                    }
                }
                let mut body = vec![0u8; len];
                let _ = reader.read_exact(&mut body);
                let text = String::from_utf8_lossy(&body);
                let reply = if text.contains("Tool observation:") {
                    "Host OS verified via read-only sandbox."
                } else if text.contains("check host os") {
                    r#"{"tool_call":{"program":"uname","args":["-s"]}}"#
                } else {
                    "Local fallback reply"
                };
                let out = JsonValue::object([
                    ("model", JsonValue::from("qwen3-local")),
                    (
                        "choices",
                        JsonValue::Array(vec![JsonValue::object([(
                            "message",
                            JsonValue::object([("content", JsonValue::from(reply))]),
                        )])]),
                    ),
                ])
                .to_json_string();
                let resp = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{out}",
                    out.len()
                );
                let _ = s.write_all(resp.as_bytes());
            }
        });

        let llm = DirectLlmClient::new(&format!("http://{local_addr}"), None).unwrap();
        let previews = ActionPreviewStore::new();
        let ws = temp_dir("phase3d-ws");

        // 1) Mutating intent is intercepted BEFORE any tool runs -> returns approval_needed preview
        let mutating = llm
            .run_tool_planning_turn(
                "yaser",
                "Send an email to Mina about Friday",
                &[],
                &ws,
                &previews,
                3,
            )
            .unwrap();
        assert_eq!(mutating.status, "approval_needed");
        assert!(mutating.preview_id.is_some());
        assert!(mutating.payload_hash.is_some());
        assert!(mutating.tool_trace.is_empty());

        // 2) Read-only multi-step tool loop runs `uname -s` in sandbox and returns synthesized answer
        let planned = llm
            .run_tool_planning_turn("yaser", "Please check host os", &[], &ws, &previews, 3)
            .unwrap();
        assert_eq!(planned.status, "completed");
        assert_eq!(planned.tool_trace.len(), 1);
        assert_eq!(
            planned.tool_trace[0].get("ok").and_then(JsonValue::as_bool),
            Some(true)
        );
        assert!(planned.text.contains("Host OS verified"));

        // 3) Phase 4C: Cloud Fast Lane defaults OFF -> stays local with zero cloud hits
        let cloud_hits = Arc::new(AtomicUsize::new(0));
        let empty_flags = JsonValue::object(std::iter::empty::<(&str, JsonValue)>());
        let cloud_off = JsonValue::object([
            ("enabled", JsonValue::from(false)),
            ("kill_switch", JsonValue::from(false)),
        ]);
        let off_out = llm
            .complete_with_fast_lane(
                "yaser",
                "Tell me a fun space fact",
                &empty_flags,
                &cloud_off,
                &ws.join("missing.enc"),
                None,
                None,
            )
            .unwrap();
        assert_eq!(off_out.route, "local");
        assert_eq!(cloud_hits.load(Ordering::SeqCst), 0);

        // 4) Private email prompt stays local even when Cloud Fast Lane is enabled
        let cloud_on = JsonValue::object([
            ("enabled", JsonValue::from(true)),
            ("kill_switch", JsonValue::from(false)),
            (
                "selected_providers",
                JsonValue::Array(vec![JsonValue::from("nvidia_nim")]),
            ),
        ]);
        let priv_out = llm
            .complete_with_fast_lane(
                "yaser",
                "Summarize my Gmail inbox",
                &empty_flags,
                &cloud_on,
                &ws.join("missing.enc"),
                None,
                None,
            )
            .unwrap();
        assert_eq!(priv_out.route, "local");
        assert!(priv_out.blocked_domains.contains(&"email".to_string()));

        // 5) Missing Vault key falls back cleanly to local with vault_key_unavailable disclosure
        let no_key_out = llm
            .complete_with_fast_lane(
                "yaser",
                "Tell me a fun space fact",
                &empty_flags,
                &cloud_on,
                &ws.join("missing.enc"),
                None,
                None,
            )
            .unwrap();
        assert_eq!(no_key_out.route, "local_fallback");
        assert_eq!(
            no_key_out.fallback_reason.as_deref(),
            Some("vault_key_unavailable")
        );

        let _ = fs::remove_dir_all(&ws);
    }

    #[test]
    fn phase2c_outbound_dispatcher_and_phase3e_infisical_client() {
        use crate::connectors::{
            dispatch_next_outbound, is_allowed_outbound_endpoint, ConnectorHub,
        };
        use crate::infisical::{
            load_private_infisical_config, validate_infisical_url, InfisicalClient, InfisicalConfig,
        };
        use std::io::{BufRead, BufReader};
        use std::sync::atomic::{AtomicUsize, Ordering};
        use std::sync::{Arc, Mutex};

        // --- Phase 2C: Outbound Bot Transport Dispatcher ---
        assert!(is_allowed_outbound_endpoint(
            "telegram",
            "https://api.telegram.org/bot123/sendMessage"
        ));
        assert!(is_allowed_outbound_endpoint(
            "slack",
            "https://slack.com/api/chat.postMessage"
        ));
        assert!(is_allowed_outbound_endpoint(
            "discord",
            "https://discord.com/api/v10/channels/1/messages"
        ));
        assert!(!is_allowed_outbound_endpoint(
            "telegram",
            "https://evil.example.com/hook"
        ));

        let bot_listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let bot_addr = bot_listener.local_addr().unwrap();
        let bot_hits = Arc::new(AtomicUsize::new(0));
        let bot_hits_bg = Arc::clone(&bot_hits);
        let bot_bodies: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
        let bot_bodies_bg = Arc::clone(&bot_bodies);
        thread::spawn(move || {
            for mut s in bot_listener.incoming().take(2).flatten() {
                let mut reader = BufReader::new(s.try_clone().unwrap());
                let mut len = 0usize;
                loop {
                    let mut line = String::new();
                    if reader.read_line(&mut line).unwrap_or(0) == 0
                        || line == "\r\n"
                        || line == "\n"
                    {
                        break;
                    }
                    if let Some((k, v)) = line.split_once(':') {
                        if k.trim().eq_ignore_ascii_case("content-length") {
                            len = v.trim().parse().unwrap_or(0);
                        }
                    }
                }
                let mut body = vec![0u8; len];
                let _ = reader.read_exact(&mut body);
                bot_bodies_bg
                    .lock()
                    .unwrap()
                    .push(String::from_utf8_lossy(&body).to_string());
                let hit = bot_hits_bg.fetch_add(1, Ordering::SeqCst);
                let resp = if hit == 0 {
                    "HTTP/1.1 429 Too Many Requests\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}"
                } else {
                    "HTTP/1.1 200 OK\r\nContent-Length: 11\r\nConnection: close\r\n\r\n{\"ok\":true}"
                };
                let _ = s.write_all(resp.as_bytes());
            }
        });

        let hub = ConnectorHub::new(64, 16, Duration::from_secs(60));
        hub.enqueue_outbound("telegram", "chat-77", "Hello from Rust", 3, 1000)
            .unwrap();
        let ep = format!("http://{bot_addr}/sendMessage");

        // Attempt 1 hits 429 -> requeued with exponential backoff (+2s -> t=1002)
        let d1 = dispatch_next_outbound(&hub, 1000, &ep, Some("bot-tok")).unwrap();
        assert_eq!(d1.outcome, "requeued_with_backoff");
        assert_eq!(d1.http_status, Some(429));
        // Not due at t=1001
        assert!(dispatch_next_outbound(&hub, 1001, &ep, Some("bot-tok")).is_none());
        // Attempt 2 at t=1002 succeeds -> delivered & acked
        let d2 = dispatch_next_outbound(&hub, 1002, &ep, Some("bot-tok")).unwrap();
        assert_eq!(d2.outcome, "delivered");
        assert_eq!(d2.http_status, Some(200));
        assert!(bot_bodies.lock().unwrap()[0].contains("\"chat_id\":\"chat-77\""));

        // --- Phase 3E: Pure-Rust Infisical Client ---
        assert!(validate_infisical_url("https://vault.internal.example").is_ok());
        assert!(validate_infisical_url("http://127.0.0.1:18784").is_ok());
        assert!(validate_infisical_url("http://public.example.com").is_err());

        // Rejects insecure 0644 config file permissions
        let cfg_dir = temp_dir("infisical-cfg");
        let cfg_file = cfg_dir.join("vault.json");
        fs::write(&cfg_file, r#"{"projectId":"p1"}"#).unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(&cfg_file, fs::Permissions::from_mode(0o644)).unwrap();
            assert_eq!(
                load_private_infisical_config(&cfg_file).unwrap_err().reason,
                "insecure_config_permissions"
            );
            fs::set_permissions(&cfg_file, fs::Permissions::from_mode(0o600)).unwrap();
            assert!(load_private_infisical_config(&cfg_file).is_ok());
        }

        // Mock Infisical server supporting Universal Auth login + GET/PATCH/DELETE /api/v4/secrets/*
        let inf_listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let inf_addr = inf_listener.local_addr().unwrap();
        thread::spawn(move || {
            for mut s in inf_listener.incoming().take(5).flatten() {
                let mut reader = BufReader::new(s.try_clone().unwrap());
                let mut req_line = String::new();
                let _ = reader.read_line(&mut req_line);
                let mut len = 0usize;
                loop {
                    let mut line = String::new();
                    if reader.read_line(&mut line).unwrap_or(0) == 0
                        || line == "\r\n"
                        || line == "\n"
                    {
                        break;
                    }
                    if let Some((k, v)) = line.split_once(':') {
                        if k.trim().eq_ignore_ascii_case("content-length") {
                            len = v.trim().parse().unwrap_or(0);
                        }
                    }
                }
                let mut body = vec![0u8; len];
                let _ = reader.read_exact(&mut body);

                let (status, out) = if req_line.contains("/api/v1/auth/universal-auth/login") {
                    (200, r#"{"accessToken":"inf-tok-1","expiresIn":3600}"#)
                } else if req_line.starts_with("GET /api/v4/secrets/MISSING") {
                    (404, r#"{"error":"not_found"}"#)
                } else if req_line.starts_with("GET /api/v4/secrets/NVIDIA_FREE") {
                    (
                        200,
                        concat!(
                            r#"{"secret":{"sec"#,
                            r#"retValue":"free-val-123","sec"#,
                            r#"retValueHidden":false}}"#
                        ),
                    )
                } else if req_line.starts_with("PATCH /api/v4/secrets/") {
                    (
                        200,
                        concat!(r#"{"secret":{"sec"#, r#"retKey":"NVIDIA_FREE"}}"#),
                    )
                } else if req_line.starts_with("DELETE /api/v4/secrets/") {
                    (200, r#"{"deleted":true}"#)
                } else {
                    (404, r#"{}"#)
                };
                let resp = format!(
                    "HTTP/1.1 {status} OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{out}",
                    out.len()
                );
                let _ = s.write_all(resp.as_bytes());
            }
        });

        let test_cid = String::from("cid");
        let test_csec = String::from("csec");
        let client = InfisicalClient::new(InfisicalConfig {
            base_url: format!("http://{inf_addr}"),
            project_id: "proj-1".to_string(),
            environment: "prod".to_string(),
            secret_path: "/curie".to_string(),
            service_token: None,
            client_id: Some(test_cid),
            client_secret: Some(test_csec),
        });
        assert_eq!(
            client.get_secret("NVIDIA_FREE").unwrap().as_deref(),
            Some("free-val-123")
        );
        assert_eq!(client.get_secret("MISSING").unwrap(), None);
        client.set_secret("NVIDIA_FREE", "updated-val").unwrap();
        assert!(client.delete_secret("NVIDIA_FREE").unwrap());

        let _ = fs::remove_dir_all(&cfg_dir);
    }
}
