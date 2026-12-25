//! Lightweight latency, throughput, and process-RSS telemetry for `curie-gateway`.

use std::collections::VecDeque;
use std::sync::{Arc, Mutex};
use std::time::Instant;

use curie_presence::json::JsonValue;

const LATENCY_WINDOW: usize = 512;

#[derive(Debug)]
struct MetricsInner {
    started_at: Instant,
    requests_total: u64,
    auth_failures: u64,
    upstream_errors: u64,
    latencies_us: VecDeque<u64>,
}

#[derive(Clone)]
pub struct GatewayMetrics {
    inner: Arc<Mutex<MetricsInner>>,
}

impl Default for GatewayMetrics {
    fn default() -> Self {
        Self::new()
    }
}

impl GatewayMetrics {
    pub fn new() -> Self {
        Self {
            inner: Arc::new(Mutex::new(MetricsInner {
                started_at: Instant::now(),
                requests_total: 0,
                auth_failures: 0,
                upstream_errors: 0,
                latencies_us: VecDeque::with_capacity(LATENCY_WINDOW),
            })),
        }
    }

    pub fn record_request(&self, elapsed_us: u64) {
        let mut guard = self.inner.lock().expect("metrics lock poisoned");
        guard.requests_total += 1;
        if guard.latencies_us.len() >= LATENCY_WINDOW {
            guard.latencies_us.pop_front();
        }
        guard.latencies_us.push_back(elapsed_us);
    }

    pub fn record_auth_failure(&self) {
        let mut guard = self.inner.lock().expect("metrics lock poisoned");
        guard.auth_failures += 1;
    }

    pub fn record_upstream_error(&self) {
        let mut guard = self.inner.lock().expect("metrics lock poisoned");
        guard.upstream_errors += 1;
    }

    pub fn uptime_seconds(&self) -> u64 {
        self.inner
            .lock()
            .expect("metrics lock poisoned")
            .started_at
            .elapsed()
            .as_secs()
    }

    pub fn snapshot_json(&self) -> JsonValue {
        let guard = self.inner.lock().expect("metrics lock poisoned");
        let mut samples: Vec<u64> = guard.latencies_us.iter().copied().collect();
        samples.sort_unstable();
        let (p50, p95, avg) = if samples.is_empty() {
            (0u64, 0u64, 0u64)
        } else {
            let p50_idx = (samples.len() - 1) / 2;
            let p95_idx = ((samples.len() - 1) * 95) / 100;
            let sum: u128 = samples.iter().map(|&v| v as u128).sum();
            (
                samples[p50_idx],
                samples[p95_idx],
                (sum / samples.len() as u128) as u64,
            )
        };

        JsonValue::object([
            (
                "uptime_seconds",
                JsonValue::from(guard.started_at.elapsed().as_secs() as i64),
            ),
            (
                "requests_total",
                JsonValue::from(guard.requests_total as i64),
            ),
            ("auth_failures", JsonValue::from(guard.auth_failures as i64)),
            (
                "upstream_errors",
                JsonValue::from(guard.upstream_errors as i64),
            ),
            ("latency_avg_us", JsonValue::from(avg as i64)),
            ("latency_p50_us", JsonValue::from(p50 as i64)),
            ("latency_p95_us", JsonValue::from(p95 as i64)),
            (
                "rss_kib",
                JsonValue::from(current_rss_kib().map(|v| v as i64)),
            ),
        ])
    }
}

/// Reads current process resident memory (RSS) in KiB on Linux from `/proc/self/status`.
pub fn current_rss_kib() -> Option<u64> {
    #[cfg(target_os = "linux")]
    {
        let status = std::fs::read_to_string("/proc/self/status").ok()?;
        for line in status.lines() {
            if let Some(rest) = line.strip_prefix("VmRSS:") {
                let num = rest.split_whitespace().next()?;
                return num.parse::<u64>().ok();
            }
        }
        None
    }
    #[cfg(not(target_os = "linux"))]
    {
        None
    }
}
