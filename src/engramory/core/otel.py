"""Dependency-free OTLP/HTTP JSON metrics and trace exporter (PLAN-027 Phase 4).

Uses only Python stdlib + existing ``httpx`` to export gauges, monotonic counters,
histograms, and trace spans to ``${OTEL_EXPORTER_OTLP_ENDPOINT}/v1/{metrics,traces}``
when ``OTEL_ENABLED=true`` without adding OpenTelemetry exporter SDK dependencies.
Strictly fail-open: collector errors never disrupt memory operations or requests.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import threading
import time
import weakref
from collections.abc import Mapping
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_MAX_PENDING_SPANS = 256
_MAX_HISTOGRAM_SAMPLES = 512
_MAX_METRIC_SERIES = 256


def _env_enabled() -> bool:
    return os.environ.get("OTEL_ENABLED", "").strip().lower() in _TRUTHY


def _otlp_attrs(attrs: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    if not attrs:
        return []
    out: list[dict[str, Any]] = []
    for key, val in sorted(attrs.items()):
        if val is None:
            continue
        k = str(key)
        if isinstance(val, bool):
            out.append({"key": k, "value": {"boolValue": val}})
        elif isinstance(val, int):
            out.append({"key": k, "value": {"intValue": str(val)}})
        elif isinstance(val, float):
            out.append({"key": k, "value": {"doubleValue": val}})
        else:
            out.append({"key": k, "value": {"stringValue": str(val)}})
    return out


class OtlpTelemetry:
    """In-process metrics accumulator and async OTLP/HTTP JSON exporter."""

    def __init__(
        self,
        *,
        service_name: str | None = None,
        endpoint: str | None = None,
        enabled: bool | None = None,
        timeout_sec: float = 2.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._service_name = (
            service_name or os.environ.get("OTEL_SERVICE_NAME", "engramory")
        ).strip() or "engramory"
        raw_ep = (
            endpoint if endpoint is not None else os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "")
        ).strip()
        self._endpoint = raw_ep.rstrip("/")
        self._enabled = (
            bool(enabled) if enabled is not None else (_env_enabled() and bool(self._endpoint))
        )
        self._timeout_sec = max(0.2, float(timeout_sec))
        self._transport = transport
        self._lock = threading.Lock()
        self._start_ns = time.time_ns()
        self._last_hist_flush_ns = self._start_ns
        self._counters: dict[tuple[str, tuple[tuple[str, Any], ...]], float] = {}
        self._gauges: dict[tuple[str, tuple[tuple[str, Any], ...]], float] = {}
        self._histograms: dict[tuple[str, tuple[tuple[str, Any], ...]], list[float]] = {}
        self._spans: list[dict[str, Any]] = []
        self._clients: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = (
            weakref.WeakKeyDictionary()
        )

    @property
    def enabled(self) -> bool:
        return self._enabled and bool(self._endpoint)

    @staticmethod
    def _attr_key(attrs: Mapping[str, Any] | None) -> tuple[tuple[str, Any], ...]:
        if not attrs:
            return ()
        return tuple(sorted((str(k), v) for k, v in attrs.items() if v is not None))

    @staticmethod
    def _ensure_series_capacity(store: dict[Any, Any], key: Any) -> None:
        if key not in store and len(store) >= _MAX_METRIC_SERIES:
            store.pop(next(iter(store)))

    def record_counter(
        self,
        name: str,
        value: float = 1.0,
        attributes: Mapping[str, Any] | None = None,
    ) -> None:
        """Accumulate a monotonic counter increment."""
        key = (name, self._attr_key(attributes))
        with self._lock:
            self._ensure_series_capacity(self._counters, key)
            self._counters[key] = self._counters.get(key, 0.0) + float(value)

    def record_gauge(
        self,
        name: str,
        value: float,
        attributes: Mapping[str, Any] | None = None,
    ) -> None:
        """Record the latest point-in-time gauge observation."""
        key = (name, self._attr_key(attributes))
        with self._lock:
            self._ensure_series_capacity(self._gauges, key)
            self._gauges[key] = float(value)

    def record_histogram(
        self,
        name: str,
        value: float,
        attributes: Mapping[str, Any] | None = None,
    ) -> None:
        """Record a latency/duration observation into a bounded sample buffer."""
        key = (name, self._attr_key(attributes))
        with self._lock:
            self._ensure_series_capacity(self._histograms, key)
            bucket = self._histograms.setdefault(key, [])
            if len(bucket) >= _MAX_HISTOGRAM_SAMPLES:
                bucket.pop(0)
            bucket.append(float(value))

    def record_span(
        self,
        name: str,
        *,
        start_time_ns: int,
        end_time_ns: int,
        attributes: Mapping[str, Any] | None = None,
        status_ok: bool = True,
        trace_id: str | None = None,
    ) -> None:
        """Buffer an OTLP span for asynchronous export."""
        if not self.enabled:
            return
        tid = (
            trace_id if isinstance(trace_id, str) and len(trace_id) == 32 else secrets.token_hex(16)
        )
        sid = secrets.token_hex(8)
        span: dict[str, Any] = {
            "traceId": tid,
            "spanId": sid,
            "name": name,
            "kind": 1,
            "startTimeUnixNano": str(int(start_time_ns)),
            "endTimeUnixNano": str(max(int(start_time_ns), int(end_time_ns))),
            "attributes": _otlp_attrs(attributes),
            "status": {"code": 1 if status_ok else 2},
        }
        with self._lock:
            if len(self._spans) >= _MAX_PENDING_SPANS:
                self._spans.pop(0)
            self._spans.append(span)

    def snapshot(self) -> dict[str, Any]:
        """Return an inspection snapshot of counters, gauges, histograms, and queued spans."""
        with self._lock:
            counters = {
                name if not ak else f"{name}:{dict(ak)}": val
                for (name, ak), val in self._counters.items()
            }
            gauges = {
                name if not ak else f"{name}:{dict(ak)}": val
                for (name, ak), val in self._gauges.items()
            }
            histograms = {
                name if not ak else f"{name}:{dict(ak)}": {
                    "count": len(vals),
                    "sum": sum(vals),
                    "max": max(vals) if vals else 0.0,
                }
                for (name, ak), vals in self._histograms.items()
            }
            span_count = len(self._spans)
        return {
            "enabled": self.enabled,
            "service_name": self._service_name,
            "counters": counters,
            "gauges": gauges,
            "histograms": histograms,
            "pending_spans": span_count,
        }

    def _client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        client = self._clients.get(loop)
        if client is None or client.is_closed or loop.is_closed():
            kwargs: dict[str, Any] = {
                "timeout": httpx.Timeout(self._timeout_sec, connect=min(1.0, self._timeout_sec))
            }
            if self._transport is not None:
                kwargs["transport"] = self._transport
            client = httpx.AsyncClient(**kwargs)
            self._clients[loop] = client
        return client

    def _build_metrics_payload(self, now_ns: int) -> dict[str, Any] | None:
        metrics: list[dict[str, Any]] = []
        with self._lock:
            counters_copy = list(self._counters.items())
            gauges_copy = list(self._gauges.items())
            hist_copy = [(k, list(v)) for k, v in self._histograms.items()]
            hist_start_ns = self._last_hist_flush_ns
            if hist_copy:
                self._histograms.clear()
                self._last_hist_flush_ns = now_ns

        if counters_copy:
            by_name: dict[str, list[dict[str, Any]]] = {}
            for (name, ak), val in counters_copy:
                by_name.setdefault(name, []).append(
                    {
                        "attributes": _otlp_attrs(dict(ak)),
                        "startTimeUnixNano": str(self._start_ns),
                        "timeUnixNano": str(now_ns),
                        "asDouble": float(val),
                    }
                )
            for name, dps in by_name.items():
                metrics.append(
                    {
                        "name": name,
                        "sum": {
                            "dataPoints": dps,
                            "aggregationTemporality": 2,
                            "isMonotonic": True,
                        },
                    }
                )

        if gauges_copy:
            by_gname: dict[str, list[dict[str, Any]]] = {}
            for (name, ak), val in gauges_copy:
                by_gname.setdefault(name, []).append(
                    {
                        "attributes": _otlp_attrs(dict(ak)),
                        "timeUnixNano": str(now_ns),
                        "asDouble": float(val),
                    }
                )
            for name, dps in by_gname.items():
                metrics.append({"name": name, "gauge": {"dataPoints": dps}})

        if hist_copy:
            by_hname: dict[str, list[dict[str, Any]]] = {}
            for (name, ak), vals in hist_copy:
                if not vals:
                    continue
                by_hname.setdefault(name, []).append(
                    {
                        "attributes": _otlp_attrs(dict(ak)),
                        "startTimeUnixNano": str(hist_start_ns),
                        "timeUnixNano": str(now_ns),
                        "count": str(len(vals)),
                        "sum": float(sum(vals)),
                        "min": float(min(vals)),
                        "max": float(max(vals)),
                        "bucketCounts": [str(len(vals))],
                        "explicitBounds": [],
                    }
                )
            for name, dps in by_hname.items():
                metrics.append(
                    {
                        "name": name,
                        "histogram": {"dataPoints": dps, "aggregationTemporality": 1},
                    }
                )

        if not metrics:
            return None
        return {
            "resourceMetrics": [
                {
                    "resource": {"attributes": _otlp_attrs({"service.name": self._service_name})},
                    "scopeMetrics": [{"scope": {"name": "engramory.otel"}, "metrics": metrics}],
                }
            ]
        }

    def _drain_spans_payload(self) -> dict[str, Any] | None:
        with self._lock:
            if not self._spans:
                return None
            spans = self._spans[:]
            self._spans.clear()
        return {
            "resourceSpans": [
                {
                    "resource": {"attributes": _otlp_attrs({"service.name": self._service_name})},
                    "scopeSpans": [{"scope": {"name": "engramory.otel"}, "spans": spans}],
                }
            ]
        }

    async def flush(self) -> bool:
        """Push buffered OTLP metrics and spans over HTTP JSON cleanly (fail-open)."""
        if not self.enabled:
            return False
        now_ns = time.time_ns()
        metrics_payload = self._build_metrics_payload(now_ns)
        spans_payload = self._drain_spans_payload()
        if metrics_payload is None and spans_payload is None:
            return True

        client = self._client()
        ok = True
        headers = {"Content-Type": "application/json"}
        for path, body in (
            ("v1/metrics", metrics_payload),
            ("v1/traces", spans_payload),
        ):
            if body is None:
                continue
            try:
                resp = await client.post(
                    f"{self._endpoint}/{path}",
                    content=json.dumps(body).encode("utf-8"),
                    headers=headers,
                )
                if resp.status_code >= 400:
                    logger.debug(
                        "OTLP export %s returned HTTP %s (ignored fail-open)",
                        path,
                        resp.status_code,
                    )
                    ok = False
            except Exception as exc:  # noqa: BLE001  # reason: telemetry export failure must never impact service health
                logger.debug("OTLP export %s skipped (fail-open): %s", path, exc)
                ok = False
        return ok

    async def aclose(self) -> None:
        """Flush buffered telemetry and close loop-bound HTTP clients."""
        try:
            await self.flush()
        except Exception as exc:  # noqa: BLE001  # reason: shutdown telemetry flush is best-effort
            logger.debug("OTLP final flush ignored: %s", exc)
        items = list(self._clients.items())
        self._clients.clear()
        for owner_loop, client in items:
            if owner_loop.is_closed():
                continue
            try:
                await client.aclose()
            except Exception as exc:  # noqa: BLE001  # reason: client teardown is best-effort
                logger.debug("OTLP client close ignored: %s", exc)


_DEFAULT_LOCK = threading.Lock()
_DEFAULT_TELEMETRY: OtlpTelemetry | None = None


def get_telemetry() -> OtlpTelemetry:
    """Return process-wide singleton OtlpTelemetry configured from env."""
    global _DEFAULT_TELEMETRY
    with _DEFAULT_LOCK:
        if _DEFAULT_TELEMETRY is None:
            _DEFAULT_TELEMETRY = OtlpTelemetry()
        return _DEFAULT_TELEMETRY
