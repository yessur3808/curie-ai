//! Cross-platform host capability detection (Linux vs. macOS).
//!
//! On Ubuntu (`target_os = "linux"`), Curie explicitly reports that it cannot
//! directly control macOS (`ubuntu_direct_control = false`).
//! On macOS (`target_os = "macos"`), this module binds directly to Apple's
//! `ApplicationServices` Accessibility API (`AXIsProcessTrusted`) and macOS Keychain
//! without requiring Swift or Xcode.

#[derive(Debug, Clone)]
pub struct HostPlatformStatus {
    pub os: &'static str,
    pub is_macos_companion: bool,
    pub ubuntu_direct_control: bool,
    pub accessibility_granted: bool,
    pub keychain_available: bool,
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
        }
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
