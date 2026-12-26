//! Constant-time API token authentication and path policy matching `connectors/api.py`.

use std::collections::HashMap;

const PUBLIC_API_PATHS: &[&str] = &[
    "/",
    "/health",
    "/oauth/google/callback",
    "/oauth/schwab/callback",
    "/oauth/x/callback",
];

const MOUNTED_WEBHOOK_PATHS: &[&str] = &["/teams/messages", "/line/webhook", "/kakao/webhook"];

/// Constant-time byte slice comparison (prevents timing leaks on token checks).
pub fn constant_time_eq(expected: &str, provided: &str) -> bool {
    let a = expected.as_bytes();
    let b = provided.as_bytes();
    if a.len() != b.len() {
        return false;
    }
    let mut diff: u8 = 0;
    for (&x, &y) in a.iter().zip(b.iter()) {
        diff |= x ^ y;
    }
    diff == 0
}

pub fn extract_request_token(headers: &HashMap<String, String>) -> String {
    if let Some(auth) = headers.get("authorization") {
        let trimmed = auth.trim();
        if trimmed.len() >= 7 && trimmed[..7].eq_ignore_ascii_case("bearer ") {
            return trimmed[7..].trim().to_string();
        }
    }
    headers
        .get("x-curie-api-token")
        .map(|s| s.trim().to_string())
        .unwrap_or_default()
}

pub fn is_public_path(method: &str, path: &str) -> bool {
    if PUBLIC_API_PATHS.contains(&path) {
        return true;
    }
    method.eq_ignore_ascii_case("POST") && MOUNTED_WEBHOOK_PATHS.contains(&path)
}

pub fn authorize_request(
    configured_token: Option<&str>,
    method: &str,
    path: &str,
    headers: &HashMap<String, String>,
) -> bool {
    let Some(expected) = configured_token.map(str::trim).filter(|s| !s.is_empty()) else {
        return true;
    };
    if is_public_path(method, path) {
        return true;
    }
    let provided = extract_request_token(headers);
    !provided.is_empty() && constant_time_eq(expected, &provided)
}

/// Validates generated audio artifact names: `^(?:voice_|curie_reply_)[a-zA-Z0-9_-]+\.(mp3|wav|ogg)$`.
pub fn is_valid_audio_artifact_name(filename: &str) -> bool {
    let Some(rest) = filename
        .strip_prefix("voice_")
        .or_else(|| filename.strip_prefix("curie_reply_"))
    else {
        return false;
    };
    let Some((stem, ext)) = rest.rsplit_once('.') else {
        return false;
    };
    if stem.is_empty() || !matches!(ext, "mp3" | "wav" | "ogg") {
        return false;
    }
    stem.bytes()
        .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}
