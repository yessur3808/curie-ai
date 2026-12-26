//! Phase 3C Native Rust Fernet-Compatible Encrypted Credential Vault Reader.
//!
//! Bit-for-bit compatible with `services/credential_vault.py` (`cryptography.fernet.Fernet`):
//!   - Fernet key = URL-safe Base64 of 32 bytes (`signing_key[0..16] || encryption_key[16..32]`)
//!   - Token = URL-safe Base64 of `0x80 || timestamp(8B BE) || iv(16B) || aes128_cbc_ciphertext || hmac_sha256(32B)`
//!   - Strict verify-then-decrypt: constant-time HMAC-SHA256 verified BEFORE AES-128-CBC decryption
//!   - Strict `0600` POSIX permission enforcement on `.curie_credentials.enc`
//!   - Record key = `sha256("{owner_id}:{provider}")` hex digest
//!   - Zero external crates; never returns raw secret values over HTTP.

use std::fs;
use std::path::{Path, PathBuf};

use curie_presence::json::{parse_json, JsonValue};

use crate::crypto::{hmac_sha256, sha256_hex};

#[cfg(unix)]
use std::os::unix::fs::PermissionsExt;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum VaultError {
    KeyMissing,
    InvalidKey,
    InsecurePermissions,
    InvalidToken,
    IoError(String),
}

impl VaultError {
    pub fn message(&self) -> String {
        match self {
            Self::KeyMissing => "CURIE_CREDENTIAL_KEY is not configured".to_string(),
            Self::InvalidKey => {
                "CURIE_CREDENTIAL_KEY is not a valid 32-byte Fernet key".to_string()
            }
            Self::InsecurePermissions => {
                "Credential store permissions must be 0600 (owner read/write only)".to_string()
            }
            Self::InvalidToken => {
                "Credential store cannot be decrypted or authenticated with the configured key"
                    .to_string()
            }
            Self::IoError(msg) => format!("Credential store I/O error: {msg}"),
        }
    }
}

pub fn base64url_decode(input: &str) -> Result<Vec<u8>, VaultError> {
    let clean: Vec<u8> = input.bytes().filter(|b| !b.is_ascii_whitespace()).collect();
    if clean.is_empty() || !clean.len().is_multiple_of(4) {
        return Err(VaultError::InvalidToken);
    }
    let mut out = Vec::with_capacity((clean.len() / 4) * 3);
    for chunk in clean.as_chunks::<4>().0 {
        let mut vals = [0u8; 4];
        let mut pad = 0usize;
        for (i, &ch) in chunk.iter().enumerate() {
            if ch == b'=' {
                pad += 1;
                vals[i] = 0;
            } else {
                if pad > 0 {
                    return Err(VaultError::InvalidToken);
                }
                vals[i] = match ch {
                    b'A'..=b'Z' => ch - b'A',
                    b'a'..=b'z' => ch - b'a' + 26,
                    b'0'..=b'9' => ch - b'0' + 52,
                    b'-' | b'+' => 62,
                    b'_' | b'/' => 63,
                    _ => return Err(VaultError::InvalidToken),
                };
            }
        }
        if pad > 2 {
            return Err(VaultError::InvalidToken);
        }
        let n = ((vals[0] as u32) << 18)
            | ((vals[1] as u32) << 12)
            | ((vals[2] as u32) << 6)
            | (vals[3] as u32);
        out.push(((n >> 16) & 0xFF) as u8);
        if pad < 2 {
            out.push(((n >> 8) & 0xFF) as u8);
        }
        if pad == 0 {
            out.push((n & 0xFF) as u8);
        }
    }
    Ok(out)
}

fn ct_eq_32(a: &[u8; 32], b: &[u8]) -> bool {
    if b.len() != 32 {
        return false;
    }
    let mut diff = 0u8;
    for (&x, &y) in a.iter().zip(b.iter()) {
        diff |= x ^ y;
    }
    diff == 0
}

/// Verifies HMAC-SHA256 and decrypts a Fernet (`0x80`) token using AES-128-CBC + PKCS7.
pub fn fernet_decrypt(fernet_key_b64: &str, token_b64: &str) -> Result<Vec<u8>, VaultError> {
    let raw_key = base64url_decode(fernet_key_b64).map_err(|_| VaultError::InvalidKey)?;
    if raw_key.len() != 32 {
        return Err(VaultError::InvalidKey);
    }
    let signing_key = &raw_key[0..16];
    let enc_key: [u8; 16] = raw_key[16..32]
        .try_into()
        .map_err(|_| VaultError::InvalidKey)?;

    let raw = base64url_decode(token_b64)?;
    // Minimum Fernet token: 1B version + 8B ts + 16B iv + 16B min ciphertext + 32B HMAC = 73B
    if raw.len() < 73 || raw[0] != 0x80 {
        return Err(VaultError::InvalidToken);
    }
    let mac_offset = raw.len() - 32;
    let signed_payload = &raw[..mac_offset];
    let provided_mac = &raw[mac_offset..];
    let expected_mac = hmac_sha256(signing_key, signed_payload);
    if !ct_eq_32(&expected_mac, provided_mac) {
        return Err(VaultError::InvalidToken);
    }

    let iv: [u8; 16] = raw[9..25]
        .try_into()
        .map_err(|_| VaultError::InvalidToken)?;
    let ciphertext = &raw[25..mac_offset];
    if ciphertext.is_empty() || !ciphertext.len().is_multiple_of(16) {
        return Err(VaultError::InvalidToken);
    }

    let mut plaintext = aes128_cbc_decrypt(&enc_key, &iv, ciphertext);
    let pad_len = *plaintext.last().ok_or(VaultError::InvalidToken)? as usize;
    if pad_len == 0 || pad_len > 16 || pad_len > plaintext.len() {
        return Err(VaultError::InvalidToken);
    }
    let pad_start = plaintext.len() - pad_len;
    if !plaintext[pad_start..]
        .iter()
        .all(|&b| b as usize == pad_len)
    {
        return Err(VaultError::InvalidToken);
    }
    plaintext.truncate(pad_start);
    Ok(plaintext)
}

pub fn record_key(owner_id: &str, provider: &str) -> String {
    sha256_hex(format!("{owner_id}:{provider}").as_bytes())
}

/// Reads an owner-scoped provider API key strictly from Curie's `0600` encrypted Fernet vault.
/// Recognizes both GPT's Companion v1 provider names (`fast-lane-nvidia`, `fast-lane-openrouter`)
/// and aliases (`nvidia_nim`, `openrouter`). Never falls back to plaintext files.
pub fn load_provider_api_key(
    owner_id: &str,
    provider_aliases: &[&str],
    store_path: &Path,
    key_b64: Option<&str>,
) -> Result<Option<String>, VaultError> {
    let Some(key) = key_b64.map(str::trim).filter(|s| !s.is_empty()) else {
        return Ok(None);
    };
    let docs = load_vault_documents(store_path, key)?;
    for &prov in provider_aliases {
        let key_hash = record_key(owner_id, prov);
        if let Some(rec) = docs.get(&key_hash).and_then(JsonValue::as_object) {
            for field in ["api_key", "key", "token"] {
                if let Some(val) = rec
                    .get(field)
                    .and_then(JsonValue::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                {
                    return Ok(Some(val.to_string()));
                }
            }
        }
    }
    Ok(None)
}

pub fn load_vault_documents(path: &Path, key_b64: &str) -> Result<JsonValue, VaultError> {
    if !path.exists() {
        return Ok(JsonValue::object(std::iter::empty::<(&str, JsonValue)>()));
    }
    #[cfg(unix)]
    {
        let meta = fs::metadata(path).map_err(|e| VaultError::IoError(e.to_string()))?;
        if (meta.permissions().mode() & 0o077) != 0 {
            return Err(VaultError::InsecurePermissions);
        }
    }
    let raw = fs::read_to_string(path).map_err(|e| VaultError::IoError(e.to_string()))?;
    let decrypted = fernet_decrypt(key_b64, raw.trim())?;
    let text = String::from_utf8(decrypted).map_err(|_| VaultError::InvalidToken)?;
    let parsed = parse_json(&text).map_err(|_| VaultError::InvalidToken)?;
    if parsed.as_object().is_none() {
        return Err(VaultError::InvalidToken);
    }
    Ok(parsed)
}

/// Checks boolean configuration status of providers in Curie's encrypted vault.
/// Never returns decrypted secret values.
pub fn vault_status_for_owner(
    owner_id: &str,
    store_path: &Path,
    key_b64: Option<&str>,
) -> JsonValue {
    let providers: &[(&str, &[&str])] = &[
        ("nvidia_nim", &["fast-lane-nvidia", "nvidia_nim"]),
        ("openrouter", &["fast-lane-openrouter", "openrouter"]),
        ("gmail", &["google:gmail"]),
        ("calendar", &["google:calendar"]),
        ("x", &["x"]),
        ("schwab", &["schwab"]),
    ];
    let Some(key) = key_b64.map(str::trim).filter(|s| !s.is_empty()) else {
        return JsonValue::object([
            ("backend", JsonValue::from("curie_vault")),
            ("vault_readable", JsonValue::from(false)),
            ("plaintextFilesForbidden", JsonValue::from(true)),
            (
                "error",
                JsonValue::from("CURIE_CREDENTIAL_KEY is not configured"),
            ),
            (
                "keysConfigured",
                JsonValue::object(
                    providers
                        .iter()
                        .map(|(label, _)| (*label, JsonValue::from(false))),
                ),
            ),
        ]);
    };

    match load_vault_documents(store_path, key) {
        Ok(docs) => {
            let configured = providers.iter().map(|(label, aliases)| {
                let present = aliases.iter().any(|prov| {
                    let key_hash = record_key(owner_id, prov);
                    docs.get(&key_hash).and_then(JsonValue::as_object).is_some()
                });
                (*label, JsonValue::from(present))
            });
            JsonValue::object([
                ("backend", JsonValue::from("curie_vault")),
                ("vault_readable", JsonValue::from(true)),
                ("plaintextFilesForbidden", JsonValue::from(true)),
                ("keysConfigured", JsonValue::object(configured)),
            ])
        }
        Err(err) => JsonValue::object([
            ("backend", JsonValue::from("curie_vault")),
            ("vault_readable", JsonValue::from(false)),
            ("plaintextFilesForbidden", JsonValue::from(true)),
            ("error", JsonValue::from(err.message())),
            (
                "keysConfigured",
                JsonValue::object(
                    providers
                        .iter()
                        .map(|(label, _)| (*label, JsonValue::from(false))),
                ),
            ),
        ]),
    }
}

pub fn default_vault_store_path() -> PathBuf {
    std::env::var("CURIE_CREDENTIAL_STORE")
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(".curie_credentials.enc"))
}

// ── Pure-Rust FIPS-197 AES-128-CBC Decryptor ────────────────────────────────

const SBOX: [u8; 256] = [
    0x63, 0x7c, 0x77, 0x7b, 0xf2, 0x6b, 0x6f, 0xc5, 0x30, 0x01, 0x67, 0x2b, 0xfe, 0xd7, 0xab, 0x76,
    0xca, 0x82, 0xc9, 0x7d, 0xfa, 0x59, 0x47, 0xf0, 0xad, 0xd4, 0xa2, 0xaf, 0x9c, 0xa4, 0x72, 0xc0,
    0xb7, 0xfd, 0x93, 0x26, 0x36, 0x3f, 0xf7, 0xcc, 0x34, 0xa5, 0xe5, 0xf1, 0x71, 0xd8, 0x31, 0x15,
    0x04, 0xc7, 0x23, 0xc3, 0x18, 0x96, 0x05, 0x9a, 0x07, 0x12, 0x80, 0xe2, 0xeb, 0x27, 0xb2, 0x75,
    0x09, 0x83, 0x2c, 0x1a, 0x1b, 0x6e, 0x5a, 0xa0, 0x52, 0x3b, 0xd6, 0xb3, 0x29, 0xe3, 0x2f, 0x84,
    0x53, 0xd1, 0x00, 0xed, 0x20, 0xfc, 0xb1, 0x5b, 0x6a, 0xcb, 0xbe, 0x39, 0x4a, 0x4c, 0x58, 0xcf,
    0xd0, 0xef, 0xaa, 0xfb, 0x43, 0x4d, 0x33, 0x85, 0x45, 0xf9, 0x02, 0x7f, 0x50, 0x3c, 0x9f, 0xa8,
    0x51, 0xa3, 0x40, 0x8f, 0x92, 0x9d, 0x38, 0xf5, 0xbc, 0xb6, 0xda, 0x21, 0x10, 0xff, 0xf3, 0xd2,
    0xcd, 0x0c, 0x13, 0xec, 0x5f, 0x97, 0x44, 0x17, 0xc4, 0xa7, 0x7e, 0x3d, 0x64, 0x5d, 0x19, 0x73,
    0x60, 0x81, 0x4f, 0xdc, 0x22, 0x2a, 0x90, 0x88, 0x46, 0xee, 0xb8, 0x14, 0xde, 0x5e, 0x0b, 0xdb,
    0xe0, 0x32, 0x3a, 0x0a, 0x49, 0x06, 0x24, 0x5c, 0xc2, 0xd3, 0xac, 0x62, 0x91, 0x95, 0xe4, 0x79,
    0xe7, 0xc8, 0x37, 0x6d, 0x8d, 0xd5, 0x4e, 0xa9, 0x6c, 0x56, 0xf4, 0xea, 0x65, 0x7a, 0xae, 0x08,
    0xba, 0x78, 0x25, 0x2e, 0x1c, 0xa6, 0xb4, 0xc6, 0xe8, 0xdd, 0x74, 0x1f, 0x4b, 0xbd, 0x8b, 0x8a,
    0x70, 0x3e, 0xb5, 0x66, 0x48, 0x03, 0xf6, 0x0e, 0x61, 0x35, 0x57, 0xb9, 0x86, 0xc1, 0x1d, 0x9e,
    0xe1, 0xf8, 0x98, 0x11, 0x69, 0xd9, 0x8e, 0x94, 0x9b, 0x1e, 0x87, 0xe9, 0xce, 0x55, 0x28, 0xdf,
    0x8c, 0xa1, 0x89, 0x0d, 0xbf, 0xe6, 0x42, 0x68, 0x41, 0x99, 0x2d, 0x0f, 0xb0, 0x54, 0xbb, 0x16,
];

const INV_SBOX: [u8; 256] = [
    0x52, 0x09, 0x6a, 0xd5, 0x30, 0x36, 0xa5, 0x38, 0xbf, 0x40, 0xa3, 0x9e, 0x81, 0xf3, 0xd7, 0xfb,
    0x7c, 0xe3, 0x39, 0x82, 0x9b, 0x2f, 0xff, 0x87, 0x34, 0x8e, 0x43, 0x44, 0xc4, 0xde, 0xe9, 0xcb,
    0x54, 0x7b, 0x94, 0x32, 0xa6, 0xc2, 0x23, 0x3d, 0xee, 0x4c, 0x95, 0x0b, 0x42, 0xfa, 0xc3, 0x4e,
    0x08, 0x2e, 0xa1, 0x66, 0x28, 0xd9, 0x24, 0xb2, 0x76, 0x5b, 0xa2, 0x49, 0x6d, 0x8b, 0xd1, 0x25,
    0x72, 0xf8, 0xf6, 0x64, 0x86, 0x68, 0x98, 0x16, 0xd4, 0xa4, 0x5c, 0xcc, 0x5d, 0x65, 0xb6, 0x92,
    0x6c, 0x70, 0x48, 0x50, 0xfd, 0xed, 0xb9, 0xda, 0x5e, 0x15, 0x46, 0x57, 0xa7, 0x8d, 0x9d, 0x84,
    0x90, 0xd8, 0xab, 0x00, 0x8c, 0xbc, 0xd3, 0x0a, 0xf7, 0xe4, 0x58, 0x05, 0xb8, 0xb3, 0x45, 0x06,
    0xd0, 0x2c, 0x1e, 0x8f, 0xca, 0x3f, 0x0f, 0x02, 0xc1, 0xaf, 0xbd, 0x03, 0x01, 0x13, 0x8a, 0x6b,
    0x3a, 0x91, 0x11, 0x41, 0x4f, 0x67, 0xdc, 0xea, 0x97, 0xf2, 0xcf, 0xce, 0xf0, 0xb4, 0xe6, 0x73,
    0x96, 0xac, 0x74, 0x22, 0xe7, 0xad, 0x35, 0x85, 0xe2, 0xf9, 0x37, 0xe8, 0x1c, 0x75, 0xdf, 0x6e,
    0x47, 0xf1, 0x1a, 0x71, 0x1d, 0x29, 0xc5, 0x89, 0x6f, 0xb7, 0x62, 0x0e, 0xaa, 0x18, 0xbe, 0x1b,
    0xfc, 0x56, 0x3e, 0x4b, 0xc6, 0xd2, 0x79, 0x20, 0x9a, 0xdb, 0xc0, 0xfe, 0x78, 0xcd, 0x5a, 0xf4,
    0x1f, 0xdd, 0xa8, 0x33, 0x88, 0x07, 0xc7, 0x31, 0xb1, 0x12, 0x10, 0x59, 0x27, 0x80, 0xec, 0x5f,
    0x60, 0x51, 0x7f, 0xa9, 0x19, 0xb5, 0x4a, 0x0d, 0x2d, 0xe5, 0x7a, 0x9f, 0x93, 0xc9, 0x9c, 0xef,
    0xa0, 0xe0, 0x3b, 0x4d, 0xae, 0x2a, 0xf5, 0xb0, 0xc8, 0xeb, 0xbb, 0x3c, 0x83, 0x53, 0x99, 0x61,
    0x17, 0x2b, 0x04, 0x7e, 0xba, 0x77, 0xd6, 0x26, 0xe1, 0x69, 0x14, 0x63, 0x55, 0x21, 0x0c, 0x7d,
];

const RCON: [u8; 10] = [0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1b, 0x36];

fn expand_aes128_key(key: &[u8; 16]) -> [[u8; 16]; 11] {
    let mut rk = [[0u8; 16]; 11];
    rk[0] = *key;
    for r in 1..=10 {
        let prev = rk[r - 1];
        let mut t = [prev[13], prev[14], prev[15], prev[12]];
        for b in &mut t {
            *b = SBOX[*b as usize];
        }
        t[0] ^= RCON[r - 1];
        let mut next = [0u8; 16];
        for i in 0..4 {
            next[i] = prev[i] ^ t[i];
        }
        for i in 4..16 {
            next[i] = prev[i] ^ next[i - 4];
        }
        rk[r] = next;
    }
    rk
}

fn gf_mul(mut a: u8, mut b: u8) -> u8 {
    let mut p = 0u8;
    for _ in 0..8 {
        if (b & 1) != 0 {
            p ^= a;
        }
        let hi = (a & 0x80) != 0;
        a <<= 1;
        if hi {
            a ^= 0x1b;
        }
        b >>= 1;
    }
    p
}

fn add_round_key(state: &mut [u8; 16], rk: &[u8; 16]) {
    for i in 0..16 {
        state[i] ^= rk[i];
    }
}

fn inv_shift_rows(s: &mut [u8; 16]) {
    // Column-major AES state
    let t = s[13];
    s[13] = s[9];
    s[9] = s[5];
    s[5] = s[1];
    s[1] = t;

    s.swap(2, 10);
    s.swap(6, 14);

    let t = s[3];
    s[3] = s[7];
    s[7] = s[11];
    s[11] = s[15];
    s[15] = t;
}

fn inv_sub_bytes(s: &mut [u8; 16]) {
    for b in s.iter_mut() {
        *b = INV_SBOX[*b as usize];
    }
}

fn inv_mix_columns(s: &mut [u8; 16]) {
    for c in 0..4 {
        let i = c * 4;
        let (a0, a1, a2, a3) = (s[i], s[i + 1], s[i + 2], s[i + 3]);
        s[i] = gf_mul(a0, 0x0e) ^ gf_mul(a1, 0x0b) ^ gf_mul(a2, 0x0d) ^ gf_mul(a3, 0x09);
        s[i + 1] = gf_mul(a0, 0x09) ^ gf_mul(a1, 0x0e) ^ gf_mul(a2, 0x0b) ^ gf_mul(a3, 0x0d);
        s[i + 2] = gf_mul(a0, 0x0d) ^ gf_mul(a1, 0x09) ^ gf_mul(a2, 0x0e) ^ gf_mul(a3, 0x0b);
        s[i + 3] = gf_mul(a0, 0x0b) ^ gf_mul(a1, 0x0d) ^ gf_mul(a2, 0x09) ^ gf_mul(a3, 0x0e);
    }
}

pub fn aes128_decrypt_block(key: &[u8; 16], block: &[u8; 16]) -> [u8; 16] {
    let rk = expand_aes128_key(key);
    let mut state = *block;
    add_round_key(&mut state, &rk[10]);
    for r in (1..10).rev() {
        inv_shift_rows(&mut state);
        inv_sub_bytes(&mut state);
        add_round_key(&mut state, &rk[r]);
        inv_mix_columns(&mut state);
    }
    inv_shift_rows(&mut state);
    inv_sub_bytes(&mut state);
    add_round_key(&mut state, &rk[0]);
    state
}

fn aes128_cbc_decrypt(key: &[u8; 16], iv: &[u8; 16], ciphertext: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(ciphertext.len());
    let mut prev = *iv;
    for chunk in ciphertext.as_chunks::<16>().0 {
        let mut block = aes128_decrypt_block(key, chunk);
        for i in 0..16 {
            block[i] ^= prev[i];
        }
        out.extend_from_slice(&block);
        prev = *chunk;
    }
    out
}
