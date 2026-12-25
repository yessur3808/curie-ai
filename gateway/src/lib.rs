pub mod admission;
pub mod auth;
pub mod dashboard;
pub mod metrics;
pub mod server;
pub mod upstream;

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
    use crate::dashboard::collect_dashboard_snapshot;
    use crate::server::{start_gateway, GatewayConfig};
    use crate::upstream::LoopbackUpstream;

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
                api_auth_token: Some(token.clone()),
                upstream: Some(upstream),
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
}
