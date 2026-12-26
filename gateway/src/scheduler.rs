//! Phase 4B Native Rust 5-Field Cron Parser & Prompt Scheduler.
//!
//! Replaces Python `services/cron_runner.py` / `cli/cron.py` schedule parsing & storage
//! with deterministic zero-dependency cron evaluation, bounded job limits, and `0600`
//! local persistence.

use std::collections::BTreeMap;
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};

use curie_presence::json::JsonValue;
use curie_presence::state::now_iso_utc;

#[cfg(unix)]
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};

const MAX_CRON_JOBS: usize = 128;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CronSchedule {
    pub raw: String,
    minutes: Vec<u8>,
    hours: Vec<u8>,
    days: Vec<u8>,
    months: Vec<u8>,
    weekdays: Vec<u8>,
}

impl CronSchedule {
    pub fn parse(expr: &str) -> Result<Self, String> {
        let fields: Vec<&str> = expr.split_whitespace().collect();
        if fields.len() != 5 {
            return Err(
                "Cron expression must have exactly 5 fields: min hour dom month dow".to_string(),
            );
        }
        let minutes = parse_field(fields[0], 0, 59)?;
        let hours = parse_field(fields[1], 0, 23)?;
        let days = parse_field(fields[2], 1, 31)?;
        let months = parse_field(fields[3], 1, 12)?;
        let weekdays = parse_field(fields[4], 0, 7)?
            .into_iter()
            .map(|d| if d == 7 { 0 } else { d })
            .collect();
        Ok(Self {
            raw: expr.trim().to_string(),
            minutes,
            hours,
            days,
            months,
            weekdays,
        })
    }

    pub fn matches_unix_utc(&self, unix_secs: u64) -> bool {
        let (month, day, weekday, hour, minute) = utc_calendar_parts(unix_secs);
        self.minutes.contains(&minute)
            && self.hours.contains(&hour)
            && self.days.contains(&day)
            && self.months.contains(&month)
            && self.weekdays.contains(&weekday)
    }
}

fn parse_field(spec: &str, min: u8, max: u8) -> Result<Vec<u8>, String> {
    let mut values = Vec::new();
    for part in spec.split(',') {
        let part = part.trim();
        if part.is_empty() {
            return Err(format!("Empty cron field part in '{spec}'"));
        }
        let (range_part, step) = match part.split_once('/') {
            Some((lhs, rhs)) => {
                let s = rhs
                    .parse::<u8>()
                    .map_err(|_| format!("Invalid cron step '{rhs}'"))?;
                if s == 0 {
                    return Err("Cron step must be >= 1".to_string());
                }
                (lhs, s)
            }
            None => (part, 1),
        };

        let (start, end) = if range_part == "*" {
            (min, max)
        } else if let Some((a, b)) = range_part.split_once('-') {
            let s = a
                .parse::<u8>()
                .map_err(|_| format!("Invalid range start '{a}'"))?;
            let e = b
                .parse::<u8>()
                .map_err(|_| format!("Invalid range end '{b}'"))?;
            if s < min || e > max || s > e {
                return Err(format!(
                    "Cron range '{range_part}' out of bounds {min}..={max}"
                ));
            }
            (s, e)
        } else {
            let v = range_part
                .parse::<u8>()
                .map_err(|_| format!("Invalid cron number '{range_part}'"))?;
            if v < min || v > max {
                return Err(format!("Cron value {v} out of bounds {min}..={max}"));
            }
            (v, if part.contains('/') { max } else { v })
        };

        let mut cur = start;
        while cur <= end {
            if !values.contains(&cur) {
                values.push(cur);
            }
            match cur.checked_add(step) {
                Some(next) if next <= end => cur = next,
                _ => break,
            }
        }
    }
    if values.is_empty() {
        return Err(format!("Cron field '{spec}' matched no values"));
    }
    values.sort_unstable();
    Ok(values)
}

/// Returns `(month 1..=12, day 1..=31, weekday 0=Sun..=6=Sat, hour 0..=23, minute 0..=59)`.
fn utc_calendar_parts(unix_secs: u64) -> (u8, u8, u8, u8, u8) {
    let days = (unix_secs / 86_400) as i64;
    let rem = unix_secs % 86_400;
    let hour = (rem / 3600) as u8;
    let minute = ((rem % 3600) / 60) as u8;
    // 1970-01-01 was Thursday (4)
    let weekday = ((days + 4).rem_euclid(7)) as u8;

    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = (doy - (153 * mp + 2) / 5 + 1) as u8;
    let month = if mp < 10 { mp + 3 } else { mp - 9 } as u8;
    (month, day, weekday, hour, minute)
}

#[derive(Debug, Clone)]
pub struct CronJob {
    pub id: String,
    pub owner_id: String,
    pub schedule: CronSchedule,
    pub prompt: String,
    pub enabled: bool,
    pub created_at: String,
}

impl CronJob {
    pub fn to_json(&self) -> JsonValue {
        JsonValue::object([
            ("id", JsonValue::from(self.id.as_str())),
            ("owner_id", JsonValue::from(self.owner_id.as_str())),
            ("schedule", JsonValue::from(self.schedule.raw.as_str())),
            ("prompt", JsonValue::from(self.prompt.as_str())),
            ("enabled", JsonValue::from(self.enabled)),
            ("created_at", JsonValue::from(self.created_at.as_str())),
        ])
    }
}

struct SchedulerInner {
    seq: u64,
    jobs: BTreeMap<String, CronJob>,
    persist_path: Option<PathBuf>,
}

#[derive(Clone)]
pub struct CronScheduler {
    inner: Arc<Mutex<SchedulerInner>>,
}

impl CronScheduler {
    pub fn new(persist_path: Option<PathBuf>) -> Self {
        Self {
            inner: Arc::new(Mutex::new(SchedulerInner {
                seq: 1,
                jobs: BTreeMap::new(),
                persist_path,
            })),
        }
    }

    pub fn add_job(
        &self,
        owner_id: &str,
        schedule_expr: &str,
        prompt: &str,
        enabled: bool,
    ) -> Result<CronJob, String> {
        let owner = owner_id.trim();
        let prompt_clean = prompt.trim();
        if owner.is_empty() || prompt_clean.is_empty() || prompt_clean.len() > 2000 {
            return Err("owner_id and non-empty prompt (<= 2000 chars) are required".to_string());
        }
        let schedule = CronSchedule::parse(schedule_expr)?;
        let mut guard = self.inner.lock().expect("cron lock poisoned");
        if guard.jobs.len() >= MAX_CRON_JOBS {
            return Err("Maximum cron job capacity reached".to_string());
        }
        let id = format!("cron-{:04}", guard.seq);
        guard.seq += 1;
        let job = CronJob {
            id: id.clone(),
            owner_id: owner.to_string(),
            schedule,
            prompt: prompt_clean.to_string(),
            enabled,
            created_at: now_iso_utc(),
        };
        guard.jobs.insert(id, job.clone());
        persist_locked(&guard);
        Ok(job)
    }

    pub fn set_enabled(&self, id: &str, enabled: bool) -> Result<CronJob, String> {
        let mut guard = self.inner.lock().expect("cron lock poisoned");
        let Some(job) = guard.jobs.get_mut(id) else {
            return Err(format!("Cron job '{id}' not found"));
        };
        job.enabled = enabled;
        let cloned = job.clone();
        persist_locked(&guard);
        Ok(cloned)
    }

    pub fn remove(&self, id: &str) -> bool {
        let mut guard = self.inner.lock().expect("cron lock poisoned");
        let removed = guard.jobs.remove(id).is_some();
        if removed {
            persist_locked(&guard);
        }
        removed
    }

    pub fn due_jobs(&self, unix_secs: u64) -> Vec<CronJob> {
        let guard = self.inner.lock().expect("cron lock poisoned");
        guard
            .jobs
            .values()
            .filter(|j| j.enabled && j.schedule.matches_unix_utc(unix_secs))
            .cloned()
            .collect()
    }

    pub fn list_json(&self) -> JsonValue {
        let guard = self.inner.lock().expect("cron lock poisoned");
        let jobs = guard.jobs.values().map(CronJob::to_json).collect();
        JsonValue::object([
            ("runtime", JsonValue::from("rust-cron-scheduler")),
            ("count", JsonValue::from(guard.jobs.len())),
            ("jobs", JsonValue::Array(jobs)),
        ])
    }
}

fn persist_locked(state: &SchedulerInner) {
    let Some(path) = &state.persist_path else {
        return;
    };
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
        #[cfg(unix)]
        let _ = fs::set_permissions(parent, fs::Permissions::from_mode(0o700));
    }
    let payload = JsonValue::object([(
        "jobs",
        JsonValue::Array(state.jobs.values().map(CronJob::to_json).collect()),
    )])
    .to_json_string();
    let tmp = path.with_extension("tmp");
    let mut opts = OpenOptions::new();
    opts.write(true).create(true).truncate(true);
    #[cfg(unix)]
    opts.mode(0o600);
    if let Ok(mut file) = opts.open(&tmp) {
        let _ = file.write_all(payload.as_bytes());
        let _ = file.sync_all();
        drop(file);
        #[cfg(unix)]
        let _ = fs::set_permissions(&tmp, fs::Permissions::from_mode(0o600));
        let _ = fs::rename(&tmp, path);
        #[cfg(unix)]
        let _ = fs::set_permissions(path, fs::Permissions::from_mode(0o600));
    }
}
