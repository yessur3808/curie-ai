"""Lightweight thread-safe per-host / per-provider circuit breaker (Phase 4).

Prevents broken or rate-limited external providers (e.g. exchangerate.host,
DuckDuckGo, oversized scrape hosts) from stalling every request with repeated
timeouts or failing retries.

States:
- ``closed``: normal traffic allowed.
- ``open``: requests fast-fail until ``recovery_timeout_seconds`` elapses.
- ``half_open``: allows one probe request; success closes, failure re-opens.
"""

from __future__ import annotations

import threading
import time
from typing import Any


class CircuitBreaker:
    """Thread-safe three-state circuit breaker."""

    def __init__(
        self,
        name: str,
        *,
        failure_threshold: int = 2,
        recovery_timeout_seconds: float = 180.0,
    ) -> None:
        self.name = str(name)
        self.failure_threshold = max(1, int(failure_threshold))
        self.recovery_timeout_seconds = max(1.0, float(recovery_timeout_seconds))
        self._lock = threading.Lock()
        self._state = "closed"
        self._consecutive_failures = 0
        self._opened_at: float | None = None
        self._last_error: str = ""
        self._total_trips = 0

    @property
    def state(self) -> str:
        with self._lock:
            self._maybe_transition_to_half_open_locked()
            return self._state

    def _maybe_transition_to_half_open_locked(self) -> None:
        if (
            self._state == "open"
            and self._opened_at is not None
            and (time.monotonic() - self._opened_at) >= self.recovery_timeout_seconds
        ):
            self._state = "half_open"

    def allow_request(self) -> bool:
        """Return True when a request should proceed, False when short-circuited."""
        with self._lock:
            self._maybe_transition_to_half_open_locked()
            return self._state in {"closed", "half_open"}

    def record_success(self) -> None:
        with self._lock:
            self._state = "closed"
            self._consecutive_failures = 0
            self._opened_at = None
            self._last_error = ""

    def record_failure(self, reason: str = "") -> None:
        with self._lock:
            self._consecutive_failures += 1
            self._last_error = str(reason or "")[:200]
            if (
                self._state == "half_open"
                or self._consecutive_failures >= self.failure_threshold
            ):
                if self._state != "open":
                    self._total_trips += 1
                self._state = "open"
                self._opened_at = time.monotonic()

    def reset(self) -> None:
        with self._lock:
            self._state = "closed"
            self._consecutive_failures = 0
            self._opened_at = None
            self._last_error = ""

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._maybe_transition_to_half_open_locked()
            remaining = 0.0
            if self._state == "open" and self._opened_at is not None:
                remaining = max(
                    0.0,
                    self.recovery_timeout_seconds
                    - (time.monotonic() - self._opened_at),
                )
            return {
                "name": self.name,
                "state": self._state,
                "consecutive_failures": self._consecutive_failures,
                "failure_threshold": self.failure_threshold,
                "recovery_remaining_seconds": round(remaining, 1),
                "total_trips": self._total_trips,
                "last_error": self._last_error,
            }


_REGISTRY_LOCK = threading.Lock()
_REGISTRY: dict[str, CircuitBreaker] = {}


def get_circuit_breaker(
    name: str,
    *,
    failure_threshold: int = 2,
    recovery_timeout_seconds: float = 180.0,
) -> CircuitBreaker:
    """Return or create a named process-wide ``CircuitBreaker``."""
    key = str(name).strip().casefold()
    with _REGISTRY_LOCK:
        breaker = _REGISTRY.get(key)
        if breaker is None:
            breaker = CircuitBreaker(
                key,
                failure_threshold=failure_threshold,
                recovery_timeout_seconds=recovery_timeout_seconds,
            )
            _REGISTRY[key] = breaker
        return breaker


def list_circuit_breakers() -> dict[str, dict[str, Any]]:
    """Return snapshots of all registered circuit breakers for diagnostics."""
    with _REGISTRY_LOCK:
        items = list(_REGISTRY.items())
    return {name: breaker.snapshot() for name, breaker in items}


def reset_all_circuit_breakers() -> None:
    """Reset and clear all registered circuit breakers (for tests and reloads)."""
    with _REGISTRY_LOCK:
        for breaker in _REGISTRY.values():
            breaker.reset()
        _REGISTRY.clear()


__all__ = [
    "CircuitBreaker",
    "get_circuit_breaker",
    "list_circuit_breakers",
    "reset_all_circuit_breakers",
]
