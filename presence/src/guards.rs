//! Deterministic safety guards for Curie Presence, Pilot, and Cloud Fast Lane.

use crate::json::JsonValue;

const FORBIDDEN_SECRET_KEYS: &[&str] = &[
    "api_key",
    "apikey",
    "nvidia_api_key",
    "openrouter_api_key",
    "secret",
    "token",
    "plaintext_key",
];

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SensitiveInputVerdict {
    pub refused: bool,
    pub reason: Option<&'static str>,
    pub message: String,
}

/// Returns true if any object key (recursively) tries to pass a plaintext secret/API key.
pub fn contains_forbidden_secret_field(value: &JsonValue) -> bool {
    match value {
        JsonValue::Object(map) => {
            for (k, v) in map {
                let lower = k.trim().to_ascii_lowercase();
                if FORBIDDEN_SECRET_KEYS.contains(&lower.as_str()) {
                    return true;
                }
                if contains_forbidden_secret_field(v) {
                    return true;
                }
            }
            false
        }
        JsonValue::Array(items) => items.iter().any(contains_forbidden_secret_field),
        _ => false,
    }
}

/// Validates that a backend URL targets only loopback (`127.0.0.1`, `localhost`, `[::1]`)
/// or HTTPS Tailscale (`*.ts.net` or CGNAT `100.64.0.0/10`).
pub fn validate_backend_url(raw: &str) -> Result<String, String> {
    let trimmed = raw.trim().trim_end_matches('/');
    let (scheme, rest) = trimmed
        .split_once("://")
        .ok_or_else(|| "backend_url must be an http:// or https:// URL".to_string())?;
    let scheme_lower = scheme.to_ascii_lowercase();
    if scheme_lower != "http" && scheme_lower != "https" {
        return Err("backend_url must use http:// or https://".to_string());
    }
    let authority = rest.split('/').next().unwrap_or("");
    if authority.is_empty() || authority.contains('@') {
        return Err("backend_url authority is invalid".to_string());
    }
    let host = if authority.starts_with('[') {
        authority
            .split(']')
            .next()
            .unwrap_or("")
            .trim_start_matches('[')
            .to_ascii_lowercase()
    } else {
        authority
            .split(':')
            .next()
            .unwrap_or("")
            .to_ascii_lowercase()
    };

    let is_loopback = matches!(host.as_str(), "127.0.0.1" | "localhost" | "::1");
    let is_tailscale = host.ends_with(".ts.net") || is_tailscale_cgnat_ipv4(&host);

    if is_loopback || (scheme_lower == "https" && is_tailscale) {
        Ok(trimmed.to_string())
    } else {
        Err(
            "backend_url must target loopback (127.0.0.1/localhost) or HTTPS Tailscale (*.ts.net / 100.64.0.0/10)"
                .to_string(),
        )
    }
}

fn is_tailscale_cgnat_ipv4(host: &str) -> bool {
    let parts: Vec<u8> = host
        .split('.')
        .filter_map(|p| p.parse::<u8>().ok())
        .collect();
    parts.len() == 4 && parts[0] == 100 && (64..=127).contains(&parts[1])
}

/// Checks whether text contains a 13–19 digit payment card number passing Luhn validation.
pub fn is_likely_payment_card(text: &str) -> bool {
    let bytes = text.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i].is_ascii_digit() {
            let mut digits = Vec::new();
            let mut j = i;
            while j < bytes.len()
                && (bytes[j].is_ascii_digit() || bytes[j] == b' ' || bytes[j] == b'-')
            {
                if bytes[j].is_ascii_digit() {
                    digits.push((bytes[j] - b'0') as u32);
                }
                j += 1;
            }
            if (13..=19).contains(&digits.len()) && luhn_valid(&digits) {
                return true;
            }
            i = j;
        } else {
            i += 1;
        }
    }
    false
}

fn luhn_valid(digits: &[u32]) -> bool {
    let mut sum = 0u32;
    let mut double = false;
    for &d in digits.iter().rev() {
        let mut val = d;
        if double {
            val *= 2;
            if val > 9 {
                val -= 9;
            }
        }
        sum += val;
        double = !double;
    }
    sum.is_multiple_of(10)
}

fn contains_word(haystack_lower: &str, needle: &str) -> bool {
    let bytes = haystack_lower.as_bytes();
    let nbytes = needle.as_bytes();
    if nbytes.is_empty() || nbytes.len() > bytes.len() {
        return false;
    }
    let mut pos = 0;
    while let Some(idx) = haystack_lower[pos..].find(needle) {
        let start = pos + idx;
        let end = start + nbytes.len();
        let left_ok = start == 0 || !bytes[start - 1].is_ascii_alphanumeric();
        let right_ok = end == bytes.len() || !bytes[end].is_ascii_alphanumeric();
        if left_ok && right_ok {
            return true;
        }
        pos = start + 1;
    }
    false
}

/// Refuses typing into macOS secure fields (`AXSecureTextField`) or typing passwords,
/// payment card numbers, CVV/CVC, OTP/MFA codes, or private keys/API tokens.
pub fn inspect_pilot_sensitive_input(
    text: &str,
    target_role: &str,
    target_label: &str,
) -> SensitiveInputVerdict {
    let role_lower = target_role.trim().to_ascii_lowercase();
    if role_lower.contains("secure") || role_lower == "axsecuretextfield" {
        return SensitiveInputVerdict {
            refused: true,
            reason: Some("secure_text_field"),
            message:
                "Refused: Pilot will never type into macOS secure/password fields (AXSecureTextField)."
                    .to_string(),
        };
    }

    if is_likely_payment_card(text) {
        return SensitiveInputVerdict {
            refused: true,
            reason: Some("payment_card_luhn"),
            message: "Refused: Pilot will never type payment card numbers.".to_string(),
        };
    }

    let combined = format!("{target_label} {text}");
    let lower = combined.to_ascii_lowercase();

    for kw in [
        "password",
        "passwd",
        "passphrase",
        "pin code",
        "secret key",
        "login code",
    ] {
        if contains_word(&lower, kw) {
            return SensitiveInputVerdict {
                refused: true,
                reason: Some("password_field"),
                message: "Refused: sensitive input blocked (password field).".to_string(),
            };
        }
    }

    for kw in ["cvv", "cvc", "security code", "card verification"] {
        if contains_word(&lower, kw) {
            return SensitiveInputVerdict {
                refused: true,
                reason: Some("cvv_or_security_code"),
                message: "Refused: sensitive input blocked (cvv or security code).".to_string(),
            };
        }
    }

    for kw in [
        "2fa",
        "mfa",
        "otp",
        "one-time code",
        "one time code",
        "one-time password",
        "authenticator code",
    ] {
        if contains_word(&lower, kw) {
            return SensitiveInputVerdict {
                refused: true,
                reason: Some("otp_or_mfa"),
                message: "Refused: sensitive input blocked (otp or mfa).".to_string(),
            };
        }
    }

    if combined.contains("-----BEGIN ") && combined.contains("PRIVATE KEY-----")
        || lower.contains("sk-") && text.len() >= 19
        || lower.contains("ghp_") && text.len() >= 24
        || lower.contains("nvapi-") && text.len() >= 22
    {
        return SensitiveInputVerdict {
            refused: true,
            reason: Some("private_key_or_token"),
            message: "Refused: sensitive input blocked (private key or token).".to_string(),
        };
    }

    SensitiveInputVerdict {
        refused: false,
        reason: None,
        message: "Input passed sensitive-field screen.".to_string(),
    }
}
