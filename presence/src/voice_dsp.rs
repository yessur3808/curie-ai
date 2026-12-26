//! Phase 5B — Pure-Rust, zero-dependency local acoustic Voice ID DSP.
//!
//! Computes deterministic 16-dimensional speaker embeddings strictly on-device from
//! PCM16 mono audio (`cloud_audio_sent = false`):
//!   - 12 log-spaced speech-formant Goertzel DFT band energies (120 Hz – 4800 Hz)
//!   - Spectral flatness (Wiener entropy: separates tonal human speech from broadband TV/noise)
//!   - Normalized zero-crossing rate
//!   - Normalized RMS energy
//!   - Normalized autocorrelation pitch strength in the human fundamental band (85 – 320 Hz)
//!
//! No audio ever leaves the local process or touches any cloud endpoint.

use std::f64::consts::PI;

pub const EMBEDDING_DIM: usize = 16;
const FORMANT_BANDS_HZ: [f64; 12] = [
    120.0, 190.0, 280.0, 400.0, 560.0, 780.0, 1080.0, 1480.0, 2000.0, 2700.0, 3600.0, 4800.0,
];

#[derive(Debug, Clone, PartialEq)]
pub struct VoiceEmbedding {
    pub vector: [f64; EMBEDDING_DIM],
    pub rms_energy: f64,
    pub spectral_flatness: f64,
    pub pitch_strength: f64,
    pub sample_rate_hz: u32,
    pub sample_count: usize,
    pub cloud_audio_sent: bool,
}

#[derive(Debug, Clone, PartialEq)]
pub struct VoiceprintProfile {
    pub centroid: [f64; EMBEDDING_DIM],
    pub sample_count: usize,
    pub sample_rate_hz: u32,
}

#[derive(Debug, Clone, PartialEq)]
pub struct VoiceVerifyDecision {
    pub score: f64,
    pub threshold: f64,
    pub accepted: bool,
    pub speaker_type: String,
    pub reason: String,
    pub cloud_audio_sent: bool,
}

/// Decodes standard RFC-4648 base64 (ignoring ASCII whitespace).
pub fn decode_base64(input: &str) -> Result<Vec<u8>, String> {
    let cleaned: Vec<u8> = input.bytes().filter(|b| !b.is_ascii_whitespace()).collect();
    if cleaned.is_empty() {
        return Ok(Vec::new());
    }
    if !cleaned.len().is_multiple_of(4) {
        return Err("Invalid base64 length".to_string());
    }
    let mut out = Vec::with_capacity((cleaned.len() / 4) * 3);
    for quad in cleaned.as_chunks::<4>().0 {
        let mut vals = [0u8; 4];
        let mut pad = 0usize;
        for (i, &b) in quad.iter().enumerate() {
            if b == b'=' {
                pad += 1;
                vals[i] = 0;
            } else if pad > 0 {
                return Err("Invalid base64 padding".to_string());
            } else {
                vals[i] = decode_b64_char(b)?;
            }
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

fn decode_b64_char(b: u8) -> Result<u8, String> {
    match b {
        b'A'..=b'Z' => Ok(b - b'A'),
        b'a'..=b'z' => Ok(b - b'a' + 26),
        b'0'..=b'9' => Ok(b - b'0' + 52),
        b'+' | b'-' => Ok(62),
        b'/' | b'_' => Ok(63),
        _ => Err(format!("Invalid base64 byte: 0x{b:02x}")),
    }
}

/// Converts little-endian signed 16-bit PCM bytes into `Vec<i16>`.
pub fn pcm16_le_bytes_to_samples(raw: &[u8]) -> Result<Vec<i16>, String> {
    if raw.is_empty() {
        return Err("Empty PCM16 audio buffer".to_string());
    }
    if !raw.len().is_multiple_of(2) {
        return Err("PCM16 audio buffer must have an even byte length".to_string());
    }
    let samples = raw
        .as_chunks::<2>()
        .0
        .iter()
        .map(|pair| i16::from_le_bytes(*pair))
        .collect();
    Ok(samples)
}

/// Extracts a deterministic, L2-normalized 16-dimensional acoustic voiceprint embedding
/// strictly locally (`cloud_audio_sent = false`).
pub fn extract_voice_embedding(samples: &[i16], sample_rate_hz: u32) -> VoiceEmbedding {
    let sr = sample_rate_hz.clamp(8_000, 48_000) as f64;
    if samples.is_empty() {
        return VoiceEmbedding {
            vector: [0.0; EMBEDDING_DIM],
            rms_energy: 0.0,
            spectral_flatness: 1.0,
            pitch_strength: 0.0,
            sample_rate_hz: sr as u32,
            sample_count: 0,
            cloud_audio_sent: false,
        };
    }

    // Cap analysis window to 32,000 samples (~2s at 16 kHz) for bounded O(N) CPU time.
    let window_len = samples.len().min(32_000);
    let mut norm = Vec::with_capacity(window_len);
    let mut sum_sq = 0.0f64;
    let mut zero_crossings = 0usize;
    let mut prev_pos = samples[0] >= 0;

    for (idx, &s) in samples[..window_len].iter().enumerate() {
        let v = (s as f64) / 32_768.0;
        sum_sq += v * v;
        let is_pos = s >= 0;
        if idx > 0 && is_pos != prev_pos {
            zero_crossings += 1;
        }
        prev_pos = is_pos;
        // Hann window reduces spectral leakage across Goertzel bins.
        let w = if window_len > 1 {
            0.5 * (1.0 - (2.0 * PI * (idx as f64) / ((window_len - 1) as f64)).cos())
        } else {
            1.0
        };
        norm.push(v * w);
    }

    let rms_energy = (sum_sq / (window_len as f64)).sqrt();
    let zcr = if window_len > 1 {
        (zero_crossings as f64) / ((window_len - 1) as f64)
    } else {
        0.0
    };

    // 12 Goertzel speech-formant band powers
    let mut band_power = [0.0f64; 12];
    let n_f = window_len as f64;
    for (i, &freq) in FORMANT_BANDS_HZ.iter().enumerate() {
        if freq >= sr * 0.49 {
            band_power[i] = 1e-12;
            continue;
        }
        let omega = 2.0 * PI * freq / sr;
        let coeff = 2.0 * omega.cos();
        let mut s_prev = 0.0f64;
        let mut s_prev2 = 0.0f64;
        for &x in &norm {
            let s_cur = x + coeff * s_prev - s_prev2;
            s_prev2 = s_prev;
            s_prev = s_cur;
        }
        let power =
            (s_prev2 * s_prev2 + s_prev * s_prev - coeff * s_prev * s_prev2).max(0.0) / (n_f * n_f);
        band_power[i] = power.max(1e-12);
    }

    // Spectral flatness = geometric_mean / arithmetic_mean in (0, 1]
    let log_sum: f64 = band_power.iter().map(|p| p.ln()).sum();
    let geo_mean = (log_sum / 12.0).exp();
    let arith_mean = band_power.iter().sum::<f64>() / 12.0;
    let spectral_flatness = if arith_mean > 1e-12 {
        (geo_mean / arith_mean).clamp(0.0, 1.0)
    } else {
        1.0
    };

    // Autocorrelation pitch strength in 85–320 Hz human voice fundamental band
    let pitch_strength = estimate_pitch_strength(&samples[..window_len], sr);

    // Assemble 16-dim feature vector using log-band magnitudes + acoustic descriptors
    let mut raw_vec = [0.0f64; EMBEDDING_DIM];
    let mean_log_mag = band_power
        .iter()
        .map(|p| (p.sqrt() + 1e-6).ln())
        .sum::<f64>()
        / 12.0;
    for i in 0..12 {
        // Mean-centered log spectral shape (volume-invariant speaker formant signature)
        raw_vec[i] = (band_power[i].sqrt() + 1e-6).ln() - mean_log_mag;
    }
    raw_vec[12] = (1.0 - spectral_flatness) * 2.0;
    raw_vec[13] = (zcr * 4.0).min(2.0);
    raw_vec[14] = (rms_energy * 3.0).min(2.0);
    raw_vec[15] = pitch_strength * 2.0;

    let vector = l2_normalize(raw_vec);

    VoiceEmbedding {
        vector,
        rms_energy,
        spectral_flatness,
        pitch_strength,
        sample_rate_hz: sr as u32,
        sample_count: samples.len(),
        cloud_audio_sent: false,
    }
}

fn estimate_pitch_strength(samples: &[i16], sr: f64) -> f64 {
    let probe_len = samples.len().min(2048);
    if probe_len < 64 {
        return 0.0;
    }
    let min_lag = ((sr / 320.0).round() as usize).max(16);
    let max_lag = ((sr / 85.0).round() as usize).min(probe_len / 2);
    if min_lag >= max_lag {
        return 0.0;
    }
    let mut energy0 = 0.0f64;
    for &s in &samples[..probe_len] {
        let v = (s as f64) / 32_768.0;
        energy0 += v * v;
    }
    if energy0 <= 1e-9 {
        return 0.0;
    }
    let mut best = 0.0f64;
    for lag in min_lag..=max_lag {
        let mut corr = 0.0f64;
        let span = probe_len - lag;
        for i in 0..span {
            let a = (samples[i] as f64) / 32_768.0;
            let b = (samples[i + lag] as f64) / 32_768.0;
            corr += a * b;
        }
        let norm_corr = (corr / energy0).clamp(0.0, 1.0);
        if norm_corr > best {
            best = norm_corr;
        }
    }
    best
}

fn l2_normalize(mut v: [f64; EMBEDDING_DIM]) -> [f64; EMBEDDING_DIM] {
    let norm = v.iter().map(|x| x * x).sum::<f64>().sqrt();
    if norm > 1e-12 {
        for x in &mut v {
            *x /= norm;
        }
    }
    v
}

pub fn cosine_similarity(a: &[f64; EMBEDDING_DIM], b: &[f64; EMBEDDING_DIM]) -> f64 {
    let dot: f64 = a.iter().zip(b.iter()).map(|(x, y)| x * y).sum();
    let na = a.iter().map(|x| x * x).sum::<f64>().sqrt();
    let nb = b.iter().map(|x| x * x).sum::<f64>().sqrt();
    if na <= 1e-12 || nb <= 1e-12 {
        0.0
    } else {
        (dot / (na * nb)).clamp(-1.0, 1.0)
    }
}

/// Detects non-voice broadband noise or flat/unvoiced media playback.
pub fn is_likely_media_or_noise(emb: &VoiceEmbedding) -> bool {
    if emb.rms_energy < 0.01 {
        return true;
    }
    // Broadband white/pink noise or compressed TV/music lacks a clear voice pitch peak
    // and exhibits elevated spectral flatness across formant bands.
    emb.spectral_flatness > 0.62 && emb.pitch_strength < 0.28
}

impl VoiceprintProfile {
    pub fn from_embeddings(embeddings: &[VoiceEmbedding]) -> Option<Self> {
        if embeddings.is_empty() {
            return None;
        }
        let mut sum = [0.0f64; EMBEDDING_DIM];
        for emb in embeddings {
            for (slot, &val) in sum.iter_mut().zip(emb.vector.iter()) {
                *slot += val;
            }
        }
        let centroid = l2_normalize(sum);
        Some(Self {
            centroid,
            sample_count: embeddings.len(),
            sample_rate_hz: embeddings[0].sample_rate_hz,
        })
    }

    pub fn verify(&self, probe: &VoiceEmbedding, threshold: f64) -> VoiceVerifyDecision {
        if is_likely_media_or_noise(probe) {
            return VoiceVerifyDecision {
                score: 0.0,
                threshold,
                accepted: false,
                speaker_type: "media".to_string(),
                reason: "media_playback_rejected".to_string(),
                cloud_audio_sent: false,
            };
        }
        let raw_sim = cosine_similarity(&self.centroid, &probe.vector);
        // Clamp cosine similarity to [0.0, 1.0] for UI score consistency
        let score = (raw_sim.clamp(0.0, 1.0) * 1000.0).round() / 1000.0;
        if score >= threshold {
            VoiceVerifyDecision {
                score,
                threshold,
                accepted: true,
                speaker_type: "owner".to_string(),
                reason: "owner_verified".to_string(),
                cloud_audio_sent: false,
            }
        } else {
            VoiceVerifyDecision {
                score,
                threshold,
                accepted: false,
                speaker_type: "unknown_speaker".to_string(),
                reason: "non_owner_voice_rejected".to_string(),
                cloud_audio_sent: false,
            }
        }
    }
}
