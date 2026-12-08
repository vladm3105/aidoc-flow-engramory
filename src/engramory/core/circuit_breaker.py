"""Stdlib-only failure-threshold circuit breaker for adapter resilience (PLAN-027 Phase 4).

Protects latency-sensitive execution paths from slow or dead upstream stores
(LiteLLM proxy, Neo4j graph engine) by failing fast once consecutive failures reach
the configured threshold and allowing controlled single-probe half-open recovery.
"""

from __future__ import annotations

import threading
import time


class CircuitOpenError(RuntimeError):
    """Raised immediately when an upstream adapter circuit breaker is open."""


class CircuitBreaker:
    """Thread/task-safe consecutive-failure circuit breaker (closed -> open -> half_open)."""

    def __init__(
        self,
        name: str,
        *,
        failure_threshold: int = 5,
        recovery_timeout_sec: float = 30.0,
    ) -> None:
        self._name = name
        self._failure_threshold = max(1, int(failure_threshold))
        self._recovery_timeout_sec = max(0.05, float(recovery_timeout_sec))
        self._state = "closed"
        self._failures = 0
        self._opened_at = 0.0
        self._half_open_in_flight = False
        self._lock = threading.Lock()

    @property
    def name(self) -> str:
        return self._name

    @property
    def state(self) -> str:
        with self._lock:
            if (
                self._state == "open"
                and (time.monotonic() - self._opened_at) >= self._recovery_timeout_sec
            ):
                return "half_open"
            return self._state

    @property
    def failure_count(self) -> int:
        with self._lock:
            return self._failures

    def allow_request(self) -> bool:
        """Return True if a call may proceed; transitions expired open -> half_open."""
        now = time.monotonic()
        with self._lock:
            if self._state == "closed":
                return True
            if self._state == "open":
                if (now - self._opened_at) >= self._recovery_timeout_sec:
                    self._state = "half_open"
                    self._half_open_in_flight = True
                    return True
                return False
            # half_open: allow a single probe at a time
            if not self._half_open_in_flight:
                self._half_open_in_flight = True
                return True
            return False

    def record_success(self) -> None:
        """Reset failures and close the circuit."""
        with self._lock:
            self._failures = 0
            self._state = "closed"
            self._half_open_in_flight = False

    def record_failure(self) -> None:
        """Increment failure counter and trip open when threshold or half-open probe fails."""
        now = time.monotonic()
        with self._lock:
            self._failures += 1
            if self._state == "half_open" or self._failures >= self._failure_threshold:
                self._state = "open"
                self._opened_at = now
            self._half_open_in_flight = False

    def record_cancelled(self) -> None:
        """Release a half-open probe slot on cancellation without penalizing closed state."""
        now = time.monotonic()
        with self._lock:
            self._half_open_in_flight = False
            if self._state == "half_open":
                self._state = "open"
                self._opened_at = now

    def reset(self) -> None:
        """Reset circuit breaker state back to closed."""
        with self._lock:
            self._failures = 0
            self._state = "closed"
            self._opened_at = 0.0
            self._half_open_in_flight = False
