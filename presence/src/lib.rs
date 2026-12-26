pub mod companion_bff;
pub mod guards;
pub mod http;
pub mod json;
pub mod macos;
pub mod state;
pub mod voice_dsp;

#[cfg(test)]
mod tests {
    use std::fs;
    use std::io::{Read, Write};
    use std::net::{SocketAddr, TcpStream};
    use std::path::PathBuf;
    use std::time::{SystemTime, UNIX_EPOCH};

    use crate::companion_bff::{
        is_owner_scoped_companion_path, normalize_presence_state, to_companion_v1_state,
        CompanionBffClient,
    };
    use crate::guards::{
        contains_forbidden_secret_field, inspect_pilot_sensitive_input, is_likely_payment_card,
        validate_backend_url,
    };
    use crate::http::{start_server, start_server_with_bff};
    use crate::json::{parse_json, JsonValue};
    use crate::macos::{
        analyze_pcm16_frame, execute_pilot_step_native, is_safe_app_name, probe_host_platform,
        PilotNativeOutcome, PilotStepRequest,
    };
    use crate::state::PresenceStore;

    fn temp_dir(prefix: &str) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!("curie-presence-{prefix}-{nanos}"));
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn http_request(
        addr: SocketAddr,
        method: &str,
        path: &str,
        body: Option<&str>,
    ) -> (u16, String, String) {
        let mut stream = TcpStream::connect(addr).unwrap();
        let payload = body.unwrap_or("");
        let req = format!(
            "{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{payload}",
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
    fn json_round_trip() {
        let raw = r#"{"ok":true,"n":42,"arr":[1,"two",null],"nested":{"s":"a\"b\nc"}}"#;
        let parsed = parse_json(raw).unwrap();
        assert_eq!(parsed.get("ok").and_then(JsonValue::as_bool), Some(true));
        assert_eq!(parsed.get("n").and_then(JsonValue::as_f64), Some(42.0));
        let reparsed = parse_json(&parsed.to_json_string()).unwrap();
        assert_eq!(parsed, reparsed);
    }

    #[test]
    fn backend_url_guard_allows_only_loopback_or_https_tailscale() {
        assert!(validate_backend_url("http://127.0.0.1:8000").is_ok());
        assert!(validate_backend_url("https://yi-server.tail123.ts.net").is_ok());
        assert!(validate_backend_url("https://100.100.10.5:8443").is_ok());
        assert!(validate_backend_url("http://yi-server.tail123.ts.net").is_err());
        assert!(validate_backend_url("https://public.example.com").is_err());
    }

    #[test]
    fn sensitive_input_guard_blocks_secure_fields_cards_and_passwords() {
        assert!(is_likely_payment_card("4111 1111 1111 1111"));
        assert!(!is_likely_payment_card("12345"));
        assert!(inspect_pilot_sensitive_input("hello", "AXSecureTextField", "").refused);
        assert!(inspect_pilot_sensitive_input("4111-1111-1111-1111", "AXTextField", "").refused);
        assert!(inspect_pilot_sensitive_input("my password is abc", "AXTextField", "").refused);
        assert!(inspect_pilot_sensitive_input("OTP 123456", "AXTextField", "").refused);
        assert!(
            !inspect_pilot_sensitive_input("Tomorrow standup at 10am", "AXTextArea", "").refused
        );
    }

    #[test]
    fn forbidden_secret_key_detection() {
        let bad_key = format!("nvidia_{}", "api_key");
        let bad = JsonValue::object([(bad_key, JsonValue::from("rejected-in-test"))]);
        assert!(contains_forbidden_secret_field(&bad));
        let ok = JsonValue::object([("enabled", JsonValue::from(true))]);
        assert!(!contains_forbidden_secret_field(&ok));
    }

    #[test]
    fn end_to_end_http_server_enforces_defaults_0600_voiceprint_and_safety_gates() {
        let state_dir = temp_dir("state");
        let web_dir = temp_dir("web");
        fs::write(web_dir.join("index.html"), "<h1>Curie Presence</h1>").unwrap();

        let store = PresenceStore::new(state_dir.clone(), None, false).unwrap();
        let server = start_server(0, web_dir.clone(), store).unwrap();

        // Hardened HTML headers + path traversal rejection
        let (status, headers, body) = http_request(server.addr, "GET", "/", None);
        assert_eq!(status, 200);
        assert!(body.contains("Curie Presence"));
        assert!(headers.contains("Content-Security-Policy: default-src 'self'"));
        assert!(headers.contains("X-Frame-Options: DENY"));

        let (bad_status, _, _) = http_request(server.addr, "GET", "/../Cargo.toml", None);
        assert_eq!(bad_status, 404);

        // Default flags are OFF
        let (st, _, state_body) = http_request(server.addr, "GET", "/api/presence/state", None);
        assert_eq!(st, 200);
        let snap = parse_json(&state_body).unwrap();
        assert_eq!(
            snap.get("runtime").and_then(JsonValue::as_str),
            Some("rust-curie-presence")
        );
        let flags = snap.get("flags").unwrap();
        assert_eq!(
            flags.get("wake_listening").and_then(JsonValue::as_bool),
            Some(false)
        );
        assert_eq!(
            flags.get("pilot_enabled").and_then(JsonValue::as_bool),
            Some(false)
        );
        assert_eq!(
            flags.get("cloud_fast_lane").and_then(JsonValue::as_bool),
            Some(false)
        );

        // Wake cannot enable before enrollment
        let (pre_st, _, _) = http_request(
            server.addr,
            "POST",
            "/api/presence/wake/config",
            Some(r#"{"enabled":true}"#),
        );
        assert_eq!(pre_st, 400);

        // Enroll 3 phrases -> persists 0600 owner voiceprint
        for i in 1..=3 {
            let (s, _, _) = http_request(
                server.addr,
                "POST",
                "/api/presence/wake/enroll",
                Some(&format!(r#"{{"phrase":"Curie phrase {i}"}}"#)),
            );
            assert_eq!(s, 200);
        }
        let vp = state_dir.join("voiceprints").join("owner.vp.json");
        assert!(vp.is_file());
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(
                fs::metadata(&vp).unwrap().permissions().mode() & 0o777,
                0o600
            );
        }

        // Media audio rejected; owner accepted
        let (_, _, media_raw) = http_request(
            server.addr,
            "POST",
            "/api/presence/wake/verify",
            Some(r#"{"speakerType":"media","score":0.22}"#),
        );
        let media = parse_json(&media_raw).unwrap();
        assert_eq!(
            media.get("accepted").and_then(JsonValue::as_bool),
            Some(false)
        );
        assert_eq!(
            media.get("cloudAudioSent").and_then(JsonValue::as_bool),
            Some(false)
        );

        // Pilot hash mismatch rejected (403); valid hash dry-runs (200); E-Stop locks
        let (bad_h, _, _) = http_request(
            server.addr,
            "POST",
            "/api/presence/pilot/approve",
            Some(r#"{"plan_id":"pilot-demo-01","payload_hash":"sha256:tampered"}"#),
        );
        assert_eq!(bad_h, 403);

        let (ok_h, _, approved_raw) = http_request(
            server.addr,
            "POST",
            "/api/presence/pilot/approve",
            Some(r#"{"plan_id":"pilot-demo-01","payload_hash":"sha256:demo-plan-0001"}"#),
        );
        assert_eq!(ok_h, 200);
        assert_eq!(
            parse_json(&approved_raw)
                .unwrap()
                .get("status")
                .and_then(JsonValue::as_str),
            Some("completed_dry_run")
        );

        let (es_st, _, es_raw) = http_request(
            server.addr,
            "POST",
            "/api/presence/pilot/emergency-stop",
            Some(r#"{"active":true,"reason":"test stop"}"#),
        );
        assert_eq!(es_st, 200);
        assert_eq!(
            parse_json(&es_raw)
                .unwrap()
                .get("emergencyStopActive")
                .and_then(JsonValue::as_bool),
            Some(true)
        );

        // Cloud rejects plaintext API keys and enforces kill switch
        let forbidden_key = format!("nvidia_{}", "api_key");
        let (key_st, _, _) = http_request(
            server.addr,
            "POST",
            "/api/presence/cloud/config",
            Some(&format!(
                r#"{{"enabled":true,"{forbidden_key}":"rejected"}}"#
            )),
        );
        assert_eq!(key_st, 400);

        let (ks_st, _, ks_raw) = http_request(
            server.addr,
            "POST",
            "/api/presence/cloud/kill-switch",
            Some(r#"{"active":true}"#),
        );
        assert_eq!(ks_st, 200);
        assert_eq!(
            parse_json(&ks_raw)
                .unwrap()
                .get("kill_switch")
                .and_then(JsonValue::as_bool),
            Some(true)
        );

        server.stop();
        let _ = fs::remove_dir_all(&state_dir);
        let _ = fs::remove_dir_all(&web_dir);
    }

    #[test]
    fn phase5_macos_pilot_executor_safety_gates_and_local_pcm16_vad() {
        let host = probe_host_platform();
        assert!(!host.cloud_audio_allowed);
        assert!(!host.ubuntu_direct_control);

        assert!(is_safe_app_name("Notes"));
        assert!(!is_safe_app_name("Notes; rm -rf /"));
        assert!(!is_safe_app_name("-a"));

        let allowlist = vec!["Notes".to_string(), "Calendar".to_string()];
        let safe_step = PilotStepRequest {
            app_name: "Notes".to_string(),
            action: "focus_app".to_string(),
            target_role: "AXApplication".to_string(),
            target_label: "Notes".to_string(),
            text_payload: String::new(),
        };

        // Dry-run succeeds without mutating UI
        assert!(matches!(
            execute_pilot_step_native(&safe_step, &allowlist, true, false),
            PilotNativeOutcome::DryRunSimulated { .. }
        ));

        // Emergency stop refuses immediately
        assert!(matches!(
            execute_pilot_step_native(&safe_step, &allowlist, true, true),
            PilotNativeOutcome::Refused { .. }
        ));

        // Non-allowlisted app refused
        let unallowed = PilotStepRequest {
            app_name: "System Settings".to_string(),
            ..safe_step.clone()
        };
        assert!(matches!(
            execute_pilot_step_native(&unallowed, &allowlist, true, false),
            PilotNativeOutcome::Refused { .. }
        ));

        // AXSecureTextField refused even in dry-run
        let password_step = PilotStepRequest {
            target_role: "AXSecureTextField".to_string(),
            text_payload: "hunter2".to_string(),
            ..safe_step.clone()
        };
        assert!(matches!(
            execute_pilot_step_native(&password_step, &allowlist, true, false),
            PilotNativeOutcome::Refused { .. }
        ));

        // On Linux host, live (dry_run=false) refuses direct macOS control
        #[cfg(not(target_os = "macos"))]
        assert!(matches!(
            execute_pilot_step_native(&safe_step, &allowlist, false, false),
            PilotNativeOutcome::Refused { reason } if reason.contains("ubuntu_host_cannot_directly_control_macos")
        ));

        // Local PCM16 VAD: silence vs synthetic speech-band sine wave, zero cloud audio
        let silence = vec![0i16; 320];
        let m_silent = analyze_pcm16_frame(&silence);
        assert!(!m_silent.speech_likely);
        assert!(!m_silent.cloud_audio_sent);

        let speech_wave: Vec<i16> = (0..320)
            .map(|i| {
                let phase = (i as f64) * 2.0 * std::f64::consts::PI * 300.0 / 16_000.0;
                (phase.sin() * 6000.0) as i16
            })
            .collect();
        let m_speech = analyze_pcm16_frame(&speech_wave);
        assert!(m_speech.speech_likely);
        assert!(m_speech.rms_energy > 0.1);
        assert!(!m_speech.cloud_audio_sent);
    }

    #[test]
    fn companion_v1_bff_injects_voice_and_owner_tokens_and_enforces_csrf() {
        use std::net::TcpListener;
        use std::sync::{Arc, Mutex};
        use std::thread;

        assert_eq!(normalize_presence_state("tool-running"), "tool_running");
        assert_eq!(
            normalize_presence_state("approval-needed"),
            "approval_needed"
        );
        assert_eq!(to_companion_v1_state("tool_running"), "tool-running");
        assert!(is_owner_scoped_companion_path("/pilot/decide"));
        assert!(!is_owner_scoped_companion_path("/status"));

        let captured = Arc::new(Mutex::new(Vec::<String>::new()));
        let captured_clone = Arc::clone(&captured);
        let mock_bridge = TcpListener::bind("127.0.0.1:0").unwrap();
        let bridge_addr = mock_bridge.local_addr().unwrap();

        thread::spawn(move || {
            for stream in mock_bridge.incoming().flatten().take(3) {
                let mut s = stream;
                let mut buf = [0u8; 4096];
                let n = s.read(&mut buf).unwrap_or(0);
                let raw = String::from_utf8_lossy(&buf[..n]).into_owned();
                captured_clone.lock().unwrap().push(raw.clone());
                let body = if raw.starts_with("GET /companion/v1/status") {
                    r#"{"version":1,"presence":{"seq":2,"state":"tool-running","transcript":"Checking"},"wake":{"enabled":false,"phrase":"Curie","enrolled":false,"samples":0,"required":3,"push_to_talk":true},"pilot":{"enabled":false,"stopped":false,"apps":[],"pending_count":0},"cloud":{"enabled":false,"providers":["nvidia","openrouter"]}}"#
                } else {
                    r#"{"status":"rejected","id":"p1"}"#
                };
                let resp = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = s.write_all(resp.as_bytes());
            }
        });

        let state_dir = temp_dir("bff-state");
        let web_dir = temp_dir("bff-web");
        fs::write(web_dir.join("index.html"), "<h1>HUD</h1>").unwrap();
        let store = PresenceStore::new(state_dir.clone(), None, false).unwrap();
        let bff = CompanionBffClient::new(
            &format!("http://{bridge_addr}/companion/v1"),
            Some("voice-tok-123".to_string()),
            Some("owner-tok-456".to_string()),
        )
        .unwrap();
        let server = start_server_with_bff(0, web_dir.clone(), store, Some(bff)).unwrap();

        // 1) Fetch CSRF token (must NOT contain voice/owner secrets)
        let (st_c, _, body_c) = http_request(server.addr, "GET", "/api/presence/csrf", None);
        assert_eq!(st_c, 200);
        assert!(!body_c.contains("voice-tok-123"));
        assert!(!body_c.contains("owner-tok-456"));
        let csrf = parse_json(&body_c)
            .unwrap()
            .get("csrf_token")
            .and_then(JsonValue::as_str)
            .unwrap()
            .to_string();

        // 2) GET /companion/v1/status proxies with Bearer token ONLY (no owner token)
        let (st_s, _, body_s) = http_request(server.addr, "GET", "/companion/v1/status", None);
        assert_eq!(st_s, 200);
        assert!(body_s.contains("tool-running"));

        // 3) POST without CSRF header is rejected (403)
        let (st_no_csrf, _, _) = http_request(
            server.addr,
            "POST",
            "/companion/v1/pilot/decide",
            Some(r#"{"id":"p1","approve":false}"#),
        );
        assert_eq!(st_no_csrf, 403);

        // 4) POST with valid CSRF header proxies to owner-scoped /pilot/decide with BOTH Bearer + X-Curie-Owner-Token
        let mut s = TcpStream::connect(server.addr).unwrap();
        let post_body = r#"{"id":"p1","approve":false}"#;
        let req = format!(
            "POST /companion/v1/pilot/decide HTTP/1.1\r\nHost: 127.0.0.1\r\nOrigin: http://127.0.0.1:8765\r\nX-Curie-CSRF: {csrf}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{post_body}",
            post_body.len()
        );
        s.write_all(req.as_bytes()).unwrap();
        let mut resp = String::new();
        s.read_to_string(&mut resp).unwrap();
        assert!(resp.starts_with("HTTP/1.1 200 OK"));

        let seen = captured.lock().unwrap();
        assert_eq!(seen.len(), 2);
        assert!(seen[0].contains("Authorization: Bearer voice-tok-123"));
        assert!(!seen[0].contains("X-Curie-Owner-Token"));
        assert!(seen[1].contains("Authorization: Bearer voice-tok-123"));
        assert!(seen[1].contains("X-Curie-Owner-Token: owner-tok-456"));

        server.stop();
        let _ = fs::remove_dir_all(&state_dir);
        let _ = fs::remove_dir_all(&web_dir);
    }

    #[test]
    fn phase5b_local_voice_dsp_enrolls_owner_and_rejects_other_speaker_and_broadband_media() {
        use crate::voice_dsp::{
            decode_base64, extract_voice_embedding, pcm16_le_bytes_to_samples, VoiceprintProfile,
        };
        use std::f64::consts::PI;

        fn synth_voice(sr: u32, len: usize, f0: f64, formants: &[f64]) -> Vec<i16> {
            (0..len)
                .map(|i| {
                    let t = (i as f64) / (sr as f64);
                    let mut v = 0.50 * (2.0 * PI * f0 * t).sin();
                    for (idx, &f) in formants.iter().enumerate() {
                        let gain = 0.30 / ((idx + 1) as f64);
                        v += gain * (2.0 * PI * f * t).sin();
                    }
                    (v.clamp(-0.95, 0.95) * 20_000.0) as i16
                })
                .collect()
        }

        // Deterministic PRNG broadband noise simulating compressed TV/media background
        fn synth_broadband_media(len: usize) -> Vec<i16> {
            let mut state: u64 = 0x9E37_79B9_7F4A_7C15;
            (0..len)
                .map(|_| {
                    state ^= state << 13;
                    state ^= state >> 7;
                    state ^= state << 17;
                    let norm = ((state & 0xFFFF) as f64 / 32_768.0) - 1.0;
                    (norm * 14_000.0) as i16
                })
                .collect()
        }

        fn encode_b64(bytes: &[u8]) -> String {
            const TABLE: &[u8; 64] =
                b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
            let mut out = String::new();
            let mut i = 0;
            while i < bytes.len() {
                let b0 = bytes[i] as u32;
                let b1 = if i + 1 < bytes.len() {
                    bytes[i + 1] as u32
                } else {
                    0
                };
                let b2 = if i + 2 < bytes.len() {
                    bytes[i + 2] as u32
                } else {
                    0
                };
                let triple = (b0 << 16) | (b1 << 8) | b2;
                out.push(TABLE[((triple >> 18) & 63) as usize] as char);
                out.push(TABLE[((triple >> 12) & 63) as usize] as char);
                out.push(if i + 1 < bytes.len() {
                    TABLE[((triple >> 6) & 63) as usize] as char
                } else {
                    '='
                });
                out.push(if i + 2 < bytes.len() {
                    TABLE[(triple & 63) as usize] as char
                } else {
                    '='
                });
                i += 3;
            }
            out
        }

        let sr = 16_000u32;
        let owner_s1 = synth_voice(sr, 2400, 125.0, &[390.0, 1080.0, 2000.0]);
        let owner_s2 = synth_voice(sr, 2400, 128.0, &[400.0, 1090.0, 1990.0]);
        let owner_s3 = synth_voice(sr, 2400, 122.0, &[395.0, 1070.0, 2010.0]);
        let owner_probe = synth_voice(sr, 2400, 126.0, &[398.0, 1085.0, 2005.0]);
        let other_speaker = synth_voice(sr, 2400, 275.0, &[780.0, 2700.0, 4800.0]);
        let media_noise = synth_broadband_media(2400);

        let e1 = extract_voice_embedding(&owner_s1, sr);
        let e2 = extract_voice_embedding(&owner_s2, sr);
        let e3 = extract_voice_embedding(&owner_s3, sr);
        assert!(!e1.cloud_audio_sent);
        let profile = VoiceprintProfile::from_embeddings(&[e1, e2, e3]).unwrap();

        let owner_res = profile.verify(&extract_voice_embedding(&owner_probe, sr), 0.78);
        assert!(owner_res.accepted, "owner probe rejected: {owner_res:?}");
        assert_eq!(owner_res.reason, "owner_verified");
        assert!(!owner_res.cloud_audio_sent);

        let stranger_res = profile.verify(&extract_voice_embedding(&other_speaker, sr), 0.78);
        assert!(
            !stranger_res.accepted,
            "other speaker should be rejected: {stranger_res:?}"
        );
        assert_eq!(stranger_res.reason, "non_owner_voice_rejected");

        let media_res = profile.verify(&extract_voice_embedding(&media_noise, sr), 0.78);
        assert!(
            !media_res.accepted,
            "broadband media should be rejected: {media_res:?}"
        );
        assert_eq!(media_res.reason, "media_playback_rejected");

        // Verify base64 + PCM16 LE round-trip and PresenceStore local enrollment/verification
        let to_b64 = |pcm: &[i16]| -> String {
            let mut raw = Vec::with_capacity(pcm.len() * 2);
            for s in pcm {
                raw.extend_from_slice(&s.to_le_bytes());
            }
            encode_b64(&raw)
        };
        let b64 = to_b64(&owner_probe);
        let roundtrip = pcm16_le_bytes_to_samples(&decode_base64(&b64).unwrap()).unwrap();
        assert_eq!(roundtrip, owner_probe);

        let state_dir = temp_dir("voice-dsp-state");
        let store = PresenceStore::new(state_dir.clone(), None, false).unwrap();
        for (idx, pcm) in [&owner_s1, &owner_s2, &owner_s3].iter().enumerate() {
            let payload = JsonValue::object([
                (
                    "phrase",
                    JsonValue::from(format!("Curie phrase {}", idx + 1)),
                ),
                ("pcm16_b64", JsonValue::from(to_b64(pcm))),
                ("sampleRateHz", JsonValue::from(16_000i64)),
            ]);
            store.record_wake_enrollment(&payload).unwrap();
        }
        let vp_text = fs::read_to_string(state_dir.join("voiceprints/owner.vp.json")).unwrap();
        assert!(vp_text.contains("embedding_centroid"));

        let verified = store.verify_wake_speaker(&JsonValue::object([
            ("pcm16_b64", JsonValue::from(to_b64(&owner_probe))),
            ("sampleRateHz", JsonValue::from(16_000i64)),
        ]));
        assert_eq!(
            verified.get("accepted").and_then(JsonValue::as_bool),
            Some(true)
        );
        assert_eq!(
            verified.get("cloudAudioSent").and_then(JsonValue::as_bool),
            Some(false)
        );

        let rejected_other = store.verify_wake_speaker(&JsonValue::object([
            ("pcm16_b64", JsonValue::from(to_b64(&other_speaker))),
            ("sampleRateHz", JsonValue::from(16_000i64)),
        ]));
        assert_eq!(
            rejected_other.get("accepted").and_then(JsonValue::as_bool),
            Some(false)
        );
        assert_eq!(
            rejected_other.get("reason").and_then(JsonValue::as_str),
            Some("non_owner_voice_rejected")
        );

        let _ = fs::remove_dir_all(&state_dir);
    }
}
