//! Phase 4B Native Rust Bounded Tool Sandbox.
//!
//! Security invariants:
//!   - NEVER invokes a shell (`sh -c` is impossible by construction).
//!   - Strict read-only binary & subcommand allowlist.
//!   - Canonical workspace path containment (blocks `..`, symlink escapes, `.env`,
//!     `.ssh`, private keys, and `.curie_credentials.enc`).
//!   - Deterministic wall-clock timeout with child kill + reap.
//!   - Bounded stdout/stderr capture (32 KiB max) + secret token redaction.

use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use curie_presence::json::JsonValue;

use crate::kernel::redact_secrets_for_memory;

const MAX_OUTPUT_BYTES: usize = 32_768;
const ALLOWED_GIT_SUBCOMMANDS: &[&str] = &["status", "log", "diff", "branch", "rev-parse"];
const ALLOWED_SYSTEM_BINARIES: &[&str] = &["uname", "uptime", "df", "free", "pwd", "date"];
const FORBIDDEN_PATH_SEGMENTS: &[&str] = &[
    ".env",
    ".ssh",
    ".gnupg",
    ".curie_credentials.enc",
    "id_rsa",
    "id_ed25519",
    ".aws",
];

#[derive(Debug, Clone)]
pub struct SandboxResult {
    pub ok: bool,
    pub exit_code: Option<i32>,
    pub stdout: String,
    pub stderr: String,
    pub duration_ms: f64,
    pub truncated: bool,
    pub timed_out: bool,
}

impl SandboxResult {
    pub fn to_json(&self) -> JsonValue {
        JsonValue::object([
            ("ok", JsonValue::from(self.ok)),
            (
                "exit_code",
                JsonValue::from(self.exit_code.map(|c| c as i64)),
            ),
            ("stdout", JsonValue::from(self.stdout.as_str())),
            ("stderr", JsonValue::from(self.stderr.as_str())),
            ("duration_ms", JsonValue::from(self.duration_ms)),
            ("truncated", JsonValue::from(self.truncated)),
            ("timed_out", JsonValue::from(self.timed_out)),
        ])
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SandboxError {
    PolicyDenied(String),
    ExecutionFailed(String),
}

impl SandboxError {
    pub fn status_code(&self) -> u16 {
        match self {
            Self::PolicyDenied(_) => 403,
            Self::ExecutionFailed(_) => 500,
        }
    }

    pub fn message(&self) -> &str {
        match self {
            Self::PolicyDenied(m) | Self::ExecutionFailed(m) => m,
        }
    }
}

/// Validates that a relative path stays strictly inside `workspace_root` and is not a secret file.
pub fn validate_workspace_path(
    workspace_root: &Path,
    raw_rel: &str,
) -> Result<PathBuf, SandboxError> {
    let trimmed = raw_rel.trim();
    if trimmed.is_empty() || trimmed.starts_with('/') || trimmed.contains('\0') {
        return Err(SandboxError::PolicyDenied(
            "Path must be a non-empty relative path inside the workspace".to_string(),
        ));
    }
    let rel = Path::new(trimmed);
    for comp in rel.components() {
        let s = comp.as_os_str().to_string_lossy();
        let lower = s.to_ascii_lowercase();
        if s == ".."
            || FORBIDDEN_PATH_SEGMENTS.contains(&lower.as_str())
            || lower.starts_with(".env.")
            || lower.ends_with(".pem")
            || lower.ends_with(".key")
        {
            return Err(SandboxError::PolicyDenied(format!(
                "Forbidden or escaping path component: {s}"
            )));
        }
    }

    let canon_root = std::fs::canonicalize(workspace_root)
        .map_err(|e| SandboxError::ExecutionFailed(format!("Invalid workspace root: {e}")))?;
    let canon_target = std::fs::canonicalize(canon_root.join(rel))
        .map_err(|_| SandboxError::PolicyDenied(format!("Path does not exist: {trimmed}")))?;
    if !canon_target.starts_with(&canon_root) {
        return Err(SandboxError::PolicyDenied(
            "Resolved path escapes workspace root".to_string(),
        ));
    }
    Ok(canon_target)
}

/// Validates binary and arguments against the strict read-only sandbox allowlist.
pub fn validate_sandbox_command(
    program: &str,
    args: &[String],
    workspace_root: &Path,
) -> Result<(String, Vec<String>), SandboxError> {
    let prog = program.trim();
    if prog.is_empty() || prog.contains('/') || prog.contains('\\') || prog.contains('\0') {
        return Err(SandboxError::PolicyDenied(
            "Program must be a bare allowlisted command name".to_string(),
        ));
    }

    for arg in args {
        if arg.contains('\0') || arg.len() > 256 {
            return Err(SandboxError::PolicyDenied("Invalid argument".to_string()));
        }
    }

    if prog == "git" {
        let Some(sub) = args.first().map(String::as_str) else {
            return Err(SandboxError::PolicyDenied(
                "git requires an allowlisted read-only subcommand".to_string(),
            ));
        };
        if !ALLOWED_GIT_SUBCOMMANDS.contains(&sub) {
            return Err(SandboxError::PolicyDenied(format!(
                "git subcommand '{sub}' is not allowed in read-only sandbox"
            )));
        }
        // Reject dangerous git config/option flags that could spawn external programs
        for arg in &args[1..] {
            if matches!(
                arg.as_str(),
                "-c" | "--config" | "--exec-path" | "--upload-pack" | "--receive-pack" | "-C"
            ) || arg.starts_with("--ext-diff")
                || arg.starts_with("--output")
            {
                return Err(SandboxError::PolicyDenied(format!(
                    "Disallowed git flag: {arg}"
                )));
            }
        }
        return Ok(("git".to_string(), args.to_vec()));
    }

    if prog == "ls" {
        let mut clean = Vec::new();
        for arg in args {
            if arg.starts_with('-') {
                if arg
                    .bytes()
                    .skip(1)
                    .all(|b| matches!(b, b'l' | b'a' | b'h' | b'1'))
                {
                    clean.push(arg.clone());
                } else {
                    return Err(SandboxError::PolicyDenied(format!(
                        "Disallowed ls flag: {arg}"
                    )));
                }
            } else {
                let checked = validate_workspace_path(workspace_root, arg)?;
                clean.push(checked.display().to_string());
            }
        }
        return Ok(("ls".to_string(), clean));
    }

    if ALLOWED_SYSTEM_BINARIES.contains(&prog) {
        for arg in args {
            if !arg.starts_with('-') || arg.len() > 16 {
                return Err(SandboxError::PolicyDenied(format!(
                    "Disallowed argument for '{prog}': {arg}"
                )));
            }
        }
        return Ok((prog.to_string(), args.to_vec()));
    }

    Err(SandboxError::PolicyDenied(format!(
        "Command '{prog}' is not in the read-only sandbox allowlist"
    )))
}

fn read_bounded(reader: &mut impl Read, limit: usize) -> (String, bool) {
    let mut buf = Vec::new();
    let mut chunk = [0u8; 2048];
    let mut truncated = false;
    while let Ok(n) = reader.read(&mut chunk) {
        if n == 0 {
            break;
        }
        let remaining = limit.saturating_sub(buf.len());
        if remaining == 0 {
            truncated = true;
            break;
        }
        let take = n.min(remaining);
        buf.extend_from_slice(&chunk[..take]);
        if take < n {
            truncated = true;
            break;
        }
    }
    let text = String::from_utf8_lossy(&buf).into_owned();
    (redact_secrets_for_memory(&text), truncated)
}

pub fn run_sandboxed_command(
    program: &str,
    args: &[String],
    workspace_root: &Path,
    timeout: Duration,
) -> Result<SandboxResult, SandboxError> {
    let (bin, clean_args) = validate_sandbox_command(program, args, workspace_root)?;
    let started = Instant::now();

    let mut child = Command::new(&bin)
        .args(&clean_args)
        .current_dir(workspace_root)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| SandboxError::ExecutionFailed(format!("spawn failed: {e}")))?;

    let bounded_timeout = timeout.clamp(Duration::from_millis(50), Duration::from_secs(15));
    let mut timed_out = false;
    let status = loop {
        match child.try_wait() {
            Ok(Some(st)) => break Some(st),
            Ok(None) => {
                if started.elapsed() >= bounded_timeout {
                    timed_out = true;
                    let _ = child.kill();
                    let _ = child.wait();
                    break None;
                }
                std::thread::sleep(Duration::from_millis(10));
            }
            Err(e) => {
                let _ = child.kill();
                return Err(SandboxError::ExecutionFailed(format!("wait failed: {e}")));
            }
        }
    };

    let (stdout, out_trunc) = child
        .stdout
        .as_mut()
        .map(|s| read_bounded(s, MAX_OUTPUT_BYTES))
        .unwrap_or_default();
    let (stderr, err_trunc) = child
        .stderr
        .as_mut()
        .map(|s| read_bounded(s, MAX_OUTPUT_BYTES))
        .unwrap_or_default();

    let exit_code = status.and_then(|s| s.code());
    Ok(SandboxResult {
        ok: !timed_out && exit_code == Some(0),
        exit_code,
        stdout,
        stderr,
        duration_ms: started.elapsed().as_secs_f64() * 1000.0,
        truncated: out_trunc || err_trunc,
        timed_out,
    })
}
