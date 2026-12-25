//! Cross-platform host capability detection, macOS Pilot Accessibility executor,
//! Keychain token lookup, and local-only PCM16 voice-activity analysis (Phase 5).
//!
//! Security invariants:
//!   - On Linux (`yi-server`), Pilot NEVER claims direct macOS control and always
//!     refuses live macOS UI execution (`ubuntu_direct_control = false`).
//!   - On macOS (`target_os = "macos"`), binds directly to Apple `ApplicationServices`
//!     (`AXIsProcessTrusted`) and macOS Keychain (`/usr/bin/security`), enforces app
//!     allowlist + sensitive-input refusal + Dry-Run mode, and never invokes a shell.
//!   - Local audio analysis runs strictly on-device (`cloud_audio_allowed = false`).

use crate::guards::inspect_pilot_sensitive_input;

#[derive(Debug, Clone)]
pub struct HostPlatformStatus {
    pub os: &'static str,
    pub is_macos_companion: bool,
    pub ubuntu_direct_control: bool,
    pub accessibility_granted: bool,
    pub keychain_available: bool,
    pub local_audio_backend: &'static str,
    pub cloud_audio_allowed: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PilotStepRequest {
    pub app_name: String,
    pub action: String,
    pub target_role: String,
    pub target_label: String,
    pub text_payload: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PilotNativeOutcome {
    DryRunSimulated { detail: String },
    Executed { detail: String },
    Refused { reason: String },
}

#[derive(Debug, Clone, PartialEq)]
pub struct PcmFrameMetrics {
    pub sample_count: usize,
    pub rms_energy: f64,
    pub peak_amplitude: f64,
    pub zero_crossing_rate: f64,
    pub speech_likely: bool,
    pub clipped_fraction: f64,
    pub cloud_audio_sent: bool,
}

#[cfg(target_os = "macos")]
#[link(name = "ApplicationServices", kind = "framework")]
extern "C" {
    fn AXIsProcessTrusted() -> bool;
}

pub fn probe_host_platform() -> HostPlatformStatus {
    #[cfg(target_os = "macos")]
    {
        // SAFETY: `AXIsProcessTrusted` is a pure C query taking no pointers.
        let trusted = unsafe { AXIsProcessTrusted() };
        HostPlatformStatus {
            os: "macos",
            is_macos_companion: true,
            ubuntu_direct_control: false,
            accessibility_granted: trusted,
            keychain_available: true,
            local_audio_backend: "coreaudio_local_only",
            cloud_audio_allowed: false,
        }
    }
    #[cfg(not(target_os = "macos"))]
    {
        HostPlatformStatus {
            os: std::env::consts::OS,
            is_macos_companion: false,
            ubuntu_direct_control: false,
            accessibility_granted: false,
            keychain_available: false,
            local_audio_backend: "linux_local_only",
            cloud_audio_allowed: false,
        }
    }
}

/// Validates that a macOS application name contains only safe characters (no shell metacharacters).
pub fn is_safe_app_name(name: &str) -> bool {
    let trimmed = name.trim();
    !trimmed.is_empty()
        && trimmed.len() <= 64
        && !trimmed.starts_with('-')
        && trimmed
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b' ' | b'.' | b'_' | b'-'))
}

/// Executes (or dry-run simulates) a single Pilot step with defense-in-depth checks:
///   1. Sensitive-input refusal (`AXSecureTextField`, passwords, Luhn cards, CVV, OTP, tokens)
///   2. Safe app name & App Allowlist enforcement
///   3. Dry-Run short-circuit (zero UI mutations)
///   4. Host OS gate (Linux server refuses direct macOS execution)
///   5. On macOS: requires `AXIsProcessTrusted()` before executing `focus_app` via `/usr/bin/open -a`
pub fn execute_pilot_step_native(
    step: &PilotStepRequest,
    app_allowlist: &[String],
    dry_run: bool,
    emergency_stop: bool,
) -> PilotNativeOutcome {
    if emergency_stop {
        return PilotNativeOutcome::Refused {
            reason: "emergency_stop_active".to_string(),
        };
    }

    let verdict =
        inspect_pilot_sensitive_input(&step.text_payload, &step.target_role, &step.target_label);
    if verdict.refused {
        return PilotNativeOutcome::Refused {
            reason: verdict.message,
        };
    }

    if !is_safe_app_name(&step.app_name) {
        return PilotNativeOutcome::Refused {
            reason: "unsafe_app_name".to_string(),
        };
    }

    if !app_allowlist.iter().any(|a| a == &step.app_name) {
        return PilotNativeOutcome::Refused {
            reason: format!("App '{}' is not in the Pilot allowlist", step.app_name),
        };
    }

    if dry_run {
        return PilotNativeOutcome::DryRunSimulated {
            detail: format!(
                "Dry-run simulated action '{}' on allowlisted app '{}' (role '{}'); zero macOS UI mutated.",
                step.action, step.app_name, step.target_role
            ),
        };
    }

    #[cfg(not(target_os = "macos"))]
    {
        PilotNativeOutcome::Refused {
            reason: "ubuntu_host_cannot_directly_control_macos: pair a macOS Companion over local/Tailscale channel".to_string(),
        }
    }

    #[cfg(target_os = "macos")]
    {
        let status = probe_host_platform();
        if !status.accessibility_granted {
            return PilotNativeOutcome::Refused {
                reason: "macos_accessibility_permission_not_granted (AXIsProcessTrusted == false)"
                    .to_string(),
            };
        }

        match step.action.as_str() {
            "focus_app" => match std::process::Command::new("/usr/bin/open")
                .args(["-a", step.app_name.trim()])
                .status()
            {
                Ok(exit) if exit.success() => PilotNativeOutcome::Executed {
                    detail: format!("Focused allowlisted macOS app '{}'.", step.app_name),
                },
                Ok(exit) => PilotNativeOutcome::Refused {
                    reason: format!("open -a failed with exit status {exit}"),
                },
                Err(err) => PilotNativeOutcome::Refused {
                    reason: format!("failed to launch /usr/bin/open: {err}"),
                },
            },
            other => PilotNativeOutcome::Refused {
                reason: format!(
                    "Action '{other}' requires interactive AXUIElement tree binding on macOS desktop"
                ),
            },
        }
    }
}

/// Pure-Rust local PCM16 mono frame analyzer for on-device Voice Activity Detection (VAD)
/// and clip/quiet diagnostics. Never transmits audio off-device.
pub fn analyze_pcm16_frame(samples: &[i16]) -> PcmFrameMetrics {
    if samples.is_empty() {
        return PcmFrameMetrics {
            sample_count: 0,
            rms_energy: 0.0,
            peak_amplitude: 0.0,
            zero_crossing_rate: 0.0,
            speech_likely: false,
            clipped_fraction: 0.0,
            cloud_audio_sent: false,
        };
    }

    let mut sum_sq = 0.0f64;
    let mut peak = 0.0f64;
    let mut clipped = 0usize;
    let mut crossings = 0usize;
    let mut prev_sign = samples[0] >= 0;

    for &s in samples {
        let norm = (s as f64) / 32_768.0;
        let abs = norm.abs();
        sum_sq += norm * norm;
        if abs > peak {
            peak = abs;
        }
        if s == i16::MAX || s == i16::MIN {
            clipped += 1;
        }
        let sign = s >= 0;
        if sign != prev_sign {
            crossings += 1;
            prev_sign = sign;
        }
    }

    let n = samples.len() as f64;
    let rms = (sum_sq / n).sqrt();
    let zcr = if samples.len() > 1 {
        crossings as f64 / (samples.len() - 1) as f64
    } else {
        0.0
    };
    let clipped_fraction = clipped as f64 / n;
    // Typical human speech band: above silence floor (0.012 RMS) and moderate zero-crossing rate.
    let speech_likely = rms >= 0.012 && (0.01..=0.45).contains(&zcr);

    PcmFrameMetrics {
        sample_count: samples.len(),
        rms_energy: rms,
        peak_amplitude: peak,
        zero_crossing_rate: zcr,
        speech_likely,
        clipped_fraction,
        cloud_audio_sent: false,
    }
}

/// Reads the Curie channel Bearer token from macOS Keychain on macOS, or from
/// `CURIE_API_AUTH_TOKEN` in the process environment (injected by Curie's Vault).
/// Plaintext token files are never read or written.
pub fn load_channel_bearer_token() -> Option<String> {
    if let Ok(token) = std::env::var("CURIE_API_AUTH_TOKEN") {
        let trimmed = token.trim();
        if !trimmed.is_empty() {
            return Some(trimmed.to_string());
        }
    }

    #[cfg(target_os = "macos")]
    {
        let output = std::process::Command::new("/usr/bin/security")
            .args([
                "find-generic-password",
                "-s",
                "ai.curie.companion.channel",
                "-a",
                "curie-tailscale-bearer-token",
                "-w",
            ])
            .output()
            .ok()?;
        if output.status.success() {
            let value = String::from_utf8(output.stdout).ok()?;
            let trimmed = value.trim();
            if !trimmed.is_empty() {
                return Some(trimmed.to_string());
            }
        }
    }

    None
}
