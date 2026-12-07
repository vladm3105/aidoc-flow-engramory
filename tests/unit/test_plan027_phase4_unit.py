"""Unit tests for PLAN-027 Phase 4 (CHG-017 / pc-task-1454):
circuit breakers, OTLP/HTTP JSON telemetry, event-driven SSE gateway + relay,
/health Valkey probe, and zero-Lua MULTI/EXEC / fallback rate limiting.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from starlette.requests import Request
from starlette.responses import StreamingResponse

from engramory.access.authz import ActorContext
from engramory.access.surface import AccessSurface
from engramory.adapters.dev.cache_valkey import ValkeyCacheAdapter
from engramory.adapters.dev.graph_neo4j import Neo4jGraphAdapter
from engramory.adapters.dev.llm_litellm import LiteLLMAdapter
from engramory.core.circuit_breaker import CircuitBreaker, CircuitOpenError
from engramory.core.memory_cache import check_rate_limit, sse_channel_key, sse_meta_key
from engramory.core.otel import OtlpTelemetry
from engramory.mcp.server import McpServer

_CTX = ActorContext(
    agent_id="agent-p4",
    project_id="proj-p4",
    tenant_id="tenant-p4",
    domain_id="dom-p4",
    scopes=frozenset({"agent", "project", "domain"}),
)


def _route_for(app: Any, path: str, method: str) -> Any:
    for route in app.routes:
        methods = getattr(route, "methods", set()) or set()
        if getattr(route, "path", None) == path and method in methods:
            return route.endpoint
    raise AssertionError(f"Route {method} {path} not found")


def _asgi_request(
    method: str,
    path: str,
    *,
    query: str = "",
    headers: Mapping[str, str] | None = None,
    body: bytes = b"",
    disconnect_after: int = 999,
) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()
    ]
    sent = False
    disconnect_checks = 0

    async def receive() -> dict[str, Any]:
        nonlocal sent, disconnect_checks
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        disconnect_checks += 1
        if disconnect_checks >= disconnect_after:
            return {"type": "http.disconnect"}
        await asyncio.sleep(0.01)
        return {"type": "http.request", "body": b"", "more_body": False}

    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "query_string": query.encode("latin-1"),
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8000),
    }
    return Request(scope, receive)


class _RelayFakeCache:
    """In-memory CachePort + sliding window + Pub/Sub test double."""

    def __init__(self, *, ping_ok: bool = True) -> None:
        self.kv: dict[str, bytes] = {}
        self.ping_ok = ping_ok
        self.published: list[tuple[str, bytes]] = []
        self.sw_calls: list[dict[str, Any]] = []
        self._subs: dict[str, asyncio.Queue[bytes]] = {}
        self._zsets: dict[str, list[tuple[float, str]]] = {}

    async def ping(self) -> bool:
        return self.ping_ok

    async def get(self, *, key: str) -> bytes | None:
        return self.kv.get(key)

    async def set(self, *, key: str, value: bytes, ttl_seconds: int | None = None) -> None:
        _ = ttl_seconds
        self.kv[key] = value

    async def delete(self, *, key: str) -> None:
        self.kv.pop(key, None)

    async def mget(self, *, keys: Sequence[str]) -> Sequence[bytes | None]:
        return [self.kv.get(k) for k in keys]

    async def incr(self, *, key: str) -> int:
        val = int(self.kv.get(key, b"0").decode("utf-8")) + 1
        self.kv[key] = str(val).encode("utf-8")
        return val

    async def set_nx(self, *, key: str, value: bytes, ttl_seconds: int | None = None) -> bool:
        _ = ttl_seconds
        if key in self.kv:
            return False
        self.kv[key] = value
        return True

    async def lpush_capped(self, *, key: str, value: bytes, max_len: int, ttl_seconds: int) -> None:
        _ = key, value, max_len, ttl_seconds

    async def lrange(self, *, key: str, start: int = 0, stop: int = -1) -> Sequence[bytes]:
        _ = key, start, stop
        return []

    async def expire(self, *, key: str, ttl_seconds: int) -> None:
        _ = key, ttl_seconds

    async def sadd(
        self, *, key: str, members: Sequence[str], ttl_seconds: int | None = None
    ) -> None:
        _ = key, members, ttl_seconds

    async def smembers(self, *, key: str) -> Sequence[str]:
        _ = key
        return []

    async def delete_many(self, *, keys: Sequence[str]) -> int:
        removed = 0
        for k in keys:
            if k in self.kv:
                self.kv.pop(k, None)
                removed += 1
        return removed

    async def sliding_window_allow(
        self, *, key: str, now_ms: int, window_ms: int, limit: int, member: str
    ) -> tuple[bool, int, int]:
        self.sw_calls.append({"key": key, "now_ms": now_ms, "window_ms": window_ms, "limit": limit})
        cutoff = now_ms - window_ms
        entries = [(ts, m) for ts, m in self._zsets.get(key, []) if ts > cutoff]
        if len(entries) >= limit:
            self._zsets[key] = entries
            retry = max(1, int((entries[0][0] + window_ms - now_ms + 999) // 1000))
            return False, 0, retry
        entries.append((float(now_ms), member))
        self._zsets[key] = entries
        return True, max(0, limit - len(entries)), 0

    async def publish(self, *, channel: str, payload: bytes) -> int:
        self.published.append((channel, payload))
        q = self._subs.get(channel)
        if q is not None:
            await q.put(payload)
            return 1
        return 0

    async def subscribe_channel(
        self,
        *,
        channel: str,
        ready_event: asyncio.Event | None = None,
    ) -> AsyncIterator[bytes]:
        q: asyncio.Queue[bytes] = asyncio.Queue()
        self._subs[channel] = q
        if ready_event is not None:
            ready_event.set()
        try:
            while True:
                item = await q.get()
                yield item
        finally:
            self._subs.pop(channel, None)

    async def close(self) -> None:
        self._subs.clear()


def test_circuit_breaker_transitions() -> None:
    cb = CircuitBreaker("test", failure_threshold=2, recovery_timeout_sec=0.06)
    assert cb.state == "closed"
    assert cb.allow_request() is True
    cb.record_failure()
    assert cb.state == "closed"
    cb.record_failure()
    assert cb.state == "open"
    assert cb.allow_request() is False

    time.sleep(0.08)
    assert cb.state == "half_open"
    assert cb.allow_request() is True
    assert cb.allow_request() is False  # only one concurrent probe permitted
    cb.record_success()
    assert cb.state == "closed"
    assert cb.failure_count == 0


@pytest.mark.asyncio
async def test_litellm_and_neo4j_circuit_breakers_fail_fast_and_fallback() -> None:
    calls = 0

    def _fail_handler(request: httpx.Request) -> httpx.Response:
        _ = request
        nonlocal calls
        calls += 1
        return httpx.Response(503, text="upstream down")

    llm = LiteLLMAdapter(
        base_url="http://litellm.local/v1",
        transport=httpx.MockTransport(_fail_handler),
        cb_failure_threshold=2,
        cb_recovery_timeout_sec=30.0,
    )
    for _ in range(2):
        with pytest.raises(httpx.HTTPStatusError):
            await llm.embed(texts=["hello"])
    assert calls == 2

    # Circuit is now open: third call raises CircuitOpenError immediately without HTTP call
    with pytest.raises(CircuitOpenError):
        await llm.embed(texts=["hello"])
    assert calls == 2
    await llm.aclose()

    # Neo4jGraphAdapter trips open -> AccessSurface context_slice falls back to PG CTE cleanly
    session_calls = 0
    bad_session = MagicMock()

    async def _run_boom(*args: Any, **kwargs: Any) -> None:
        _ = args, kwargs
        nonlocal session_calls
        session_calls += 1
        raise OSError("bolt refused")

    bad_session.run = AsyncMock(side_effect=_run_boom)
    driver = MagicMock()
    driver.session = MagicMock(
        return_value=MagicMock(
            __aenter__=AsyncMock(return_value=bad_session),
            __aexit__=AsyncMock(return_value=False),
        )
    )
    graph = Neo4jGraphAdapter(
        driver=driver,
        cb_failure_threshold=1,
        cb_recovery_timeout_sec=30.0,
    )
    with pytest.raises(OSError):
        await graph.neighbors(id="SPEC-01", tenant_id="t1")
    assert session_calls == 1
    with pytest.raises(CircuitOpenError):
        await graph.neighbors(id="SPEC-01", tenant_id="t1")
    assert session_calls == 1

    repo = MagicMock()
    repo.record_audit = AsyncMock(return_value=None)
    repo.find_ancestors = AsyncMock(return_value=[{"id": "EARS-01", "labels": ["EARS"]}])
    surface = AccessSurface(repo, graph=graph)
    nodes = await surface.context_slice(_CTX, task_id="SPEC-01", scope="project")
    assert [n["id"] for n in nodes] == ["EARS-01"]
    assert session_calls == 1  # Fast-failed without waiting on Bolt socket


@pytest.mark.asyncio
async def test_otlp_telemetry_http_export_and_failopen(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[tuple[str, dict[str, Any]]] = []

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        captured.append((request.url.path, json.loads(request.content.decode("utf-8"))))
        return httpx.Response(200, json={"partialSuccess": {}})

    tel = OtlpTelemetry(
        service_name="engramory-test",
        endpoint="http://otel-collector.local:4318",
        enabled=True,
        transport=httpx.MockTransport(_ok_handler),
    )
    tel.record_counter("engramory.cache.hits", 2.0, {"tier": "l2"})
    tel.record_gauge("engramory.mcp.sse_active_sessions", 4.0)
    tel.record_histogram("engramory.worker.pass_duration_ms", 12.5)
    now_ns = time.time_ns()
    tel.record_span("worker.pass", start_time_ns=now_ns, end_time_ns=now_ns + 5_000_000)

    snap = tel.snapshot()
    assert snap["enabled"] is True
    assert snap["pending_spans"] == 1
    assert await tel.flush() is True
    paths = [p for p, _ in captured]
    assert "/v1/metrics" in paths
    assert "/v1/traces" in paths
    metrics_body = next(b for p, b in captured if p == "/v1/metrics")
    assert (
        metrics_body["resourceMetrics"][0]["resource"]["attributes"][0]["value"]["stringValue"]
        == "engramory-test"
    )
    await tel.aclose()

    # Fail-open on collector outage
    bad_tel = OtlpTelemetry(
        service_name="engramory-test",
        endpoint="http://otel-collector.local:4318",
        enabled=True,
        transport=httpx.MockTransport(lambda req: httpx.Response(503)),
    )
    bad_tel.record_counter("engramory.cache.misses", 1.0)
    assert await bad_tel.flush() is False
    await bad_tel.aclose()

    # Disabled telemetry does not emit over wire
    monkeypatch.delenv("OTEL_ENABLED", raising=False)
    off_tel = OtlpTelemetry(endpoint="", enabled=False)
    off_tel.record_span("noop", start_time_ns=now_ns, end_time_ns=now_ns + 1000)
    assert off_tel.snapshot()["pending_spans"] == 0
    assert await off_tel.flush() is False


@pytest.mark.asyncio
async def test_sse_cap_keepalive_cross_replica_relay_rate_limit_and_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENGRAMORY_MAX_SSE_SESSIONS", "1")
    monkeypatch.setenv("ENGRAMORY_SSE_KEEPALIVE_SEC", "0.08")
    monkeypatch.setenv("ENGRAMORY_SSE_IDLE_TIMEOUT_SEC", "0.35")
    monkeypatch.setenv("ENGRAMORY_RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("ENGRAMORY_RATE_LIMIT_READ_RPM", "2")
    monkeypatch.setenv("ENGRAMORY_RATE_LIMIT_WINDOW_SEC", "60")

    repo = MagicMock()
    repo.record_audit = AsyncMock(return_value=None)
    cache_ok = _RelayFakeCache(ping_ok=True)
    surface = AccessSurface(repo, cache=cache_ok)
    server = McpServer(surface, _CTX, auth_enabled=False)
    app = server.create_http_app()

    health_ep = _route_for(app, "/health", "GET")
    sse_ep = _route_for(app, "/sse", "GET")
    msg_ep = _route_for(app, "/messages", "POST")

    # /health includes valkey='ok' + sse_active_sessions
    res_h = await health_ep()
    body_h = json.loads(res_h.body.decode("utf-8"))
    assert res_h.status_code == 200
    assert body_h["checks"]["valkey"] == "ok"
    assert body_h["sse_active_sessions"] == 0

    # Valkey ping failure reports 'degraded' while keeping HTTP 200 when DB is healthy
    cache_ok.ping_ok = False
    res_h_deg = await health_ep()
    assert res_h_deg.status_code == 200
    assert json.loads(res_h_deg.body.decode("utf-8"))["checks"]["valkey"] == "degraded"
    cache_ok.ping_ok = True

    # SSE event-driven keepalive + Pub/Sub relay + idle cap
    req_sse1 = _asgi_request("GET", "/sse", headers={"x-tenant-id": "tenant-p4"})
    resp_sse1 = await sse_ep(req_sse1)
    assert isinstance(resp_sse1, StreamingResponse)
    gen = resp_sse1.body_iterator
    first_chunk = await asyncio.wait_for(anext(gen), timeout=1.0)
    assert "event: endpoint" in first_chunk
    sess_id = first_chunk.split("session_id=")[1].strip()
    assert sse_meta_key(sess_id) in cache_ok.kv

    # Second concurrent SSE connection triggers 503 capacity limit while first is active
    resp_sse2 = await sse_ep(_asgi_request("GET", "/sse"))
    assert resp_sse2.status_code == 503

    # Wait past keepalive interval -> yields ': keepalive\n\n' cleanly
    keepalive_chunk = await asyncio.wait_for(anext(gen), timeout=1.0)
    assert keepalive_chunk == ": keepalive\n\n"

    # Simulated Valkey Pub/Sub message arrives via relay
    await cache_ok.publish(channel=sse_channel_key(sess_id), payload=b'{"id":77,"result":{}}')
    relayed_chunk = await asyncio.wait_for(anext(gen), timeout=1.0)
    assert '"id":77' in relayed_chunk
    await gen.aclose()
    assert sess_id not in app.state.sessions
    assert sse_meta_key(sess_id) not in cache_ok.kv

    # Cross-replica principal enforcement & Pub/Sub publish
    remote_sid = "remote-sess-99"
    cache_ok.kv[sse_meta_key(remote_sid)] = json.dumps(
        {"tenant_id": "tenant-p4", "agent_id": "other-agent", "auth_enabled": True}
    ).encode("utf-8")
    r_cross = await msg_ep(
        _asgi_request(
            "POST",
            "/messages",
            query=f"session_id={remote_sid}",
            body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}).encode("utf-8"),
        )
    )
    assert r_cross.status_code == 403
    assert json.loads(r_cross.body.decode("utf-8"))["error"]["code"] == -32003

    cache_ok.kv[sse_meta_key(remote_sid)] = json.dumps(
        {"tenant_id": "tenant-p4", "agent_id": "agent-p4", "auth_enabled": True}
    ).encode("utf-8")
    r_same = await msg_ep(
        _asgi_request(
            "POST",
            "/messages",
            query=f"session_id={remote_sid}",
            body=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "initialize"}).encode("utf-8"),
        )
    )
    assert r_same.status_code == 200
    assert any(ch == sse_channel_key(remote_sid) for ch, _ in cache_ok.published)

    # Third request within 60s hits READ_RPM=2 sliding-window limit -> HTTP 429 + Retry-After
    r_429 = await msg_ep(
        _asgi_request(
            "POST",
            "/messages",
            body=json.dumps({"jsonrpc": "2.0", "id": 3, "method": "initialize"}).encode("utf-8"),
        )
    )
    assert r_429.status_code == 429
    assert int(r_429.headers["Retry-After"]) >= 1
    assert json.loads(r_429.body.decode("utf-8"))["error"]["code"] == -32029


@pytest.mark.asyncio
async def test_local_fallback_rate_limiter_and_valkey_failopen_circuit() -> None:
    local_win: dict[str, Any] = {}
    ok1, rem1, ra1 = await check_rate_limit(
        None,
        tenant_id="t1",
        agent_id="a1",
        action_group="read",
        limit=2,
        window_seconds=60,
        local_windows=local_win,
    )
    ok2, rem2, _ = await check_rate_limit(
        None,
        tenant_id="t1",
        agent_id="a1",
        action_group="read",
        limit=2,
        window_seconds=60,
        local_windows=local_win,
    )
    ok3, rem3, ra3 = await check_rate_limit(
        None,
        tenant_id="t1",
        agent_id="a1",
        action_group="read",
        limit=2,
        window_seconds=60,
        local_windows=local_win,
    )
    assert (ok1, rem1, ra1) == (True, 1, 0)
    assert (ok2, rem2) == (True, 0)
    assert (ok3, rem3) == (False, 0)
    assert ra3 >= 1

    # Unreachable Valkey adapter fails open on sliding_window_allow without raising
    dead = ValkeyCacheAdapter(
        "redis://127.0.0.1:59997/0", socket_connect_timeout=0.05, socket_timeout=0.05
    )
    try:
        allow_res = await dead.sliding_window_allow(
            key="eng:rl:dead", now_ms=1000, window_ms=60000, limit=5, member="m1"
        )
        assert allow_res == (True, 5, 0)
        assert await dead.publish(channel="eng:sse:dead", payload=b"hi") == 0
    finally:
        await dead.aclose()


@pytest.mark.asyncio
async def test_half_open_cancellation_and_otlp_delta_temporality_and_cardinality() -> None:
    from engramory.mcp.server import _normalized_mcp_method

    assert _normalized_mcp_method("tools/call") == "tools/call"
    assert _normalized_mcp_method("custom/attacker-method-123") == "other"

    # Half-open cancellation in Neo4jGraphAdapter must release probe slot instead of wedging forever
    driver = MagicMock()
    hang_ev = asyncio.Event()

    async def _hang(*args: Any, **kwargs: Any) -> None:
        _ = args, kwargs
        await hang_ev.wait()

    ok_res = MagicMock()
    ok_res.data = AsyncMock(return_value=[])
    call_idx = 0

    async def _run_cancel_then_ok(*args: Any, **kwargs: Any) -> Any:
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            raise OSError("initial failure")
        if call_idx == 2:
            await hang_ev.wait()
        return ok_res

    sess = MagicMock()
    sess.run = AsyncMock(side_effect=_run_cancel_then_ok)
    driver.session = MagicMock(
        return_value=MagicMock(
            __aenter__=AsyncMock(return_value=sess),
            __aexit__=AsyncMock(return_value=False),
        )
    )
    graph = Neo4jGraphAdapter(
        driver=driver,
        cb_failure_threshold=1,
        cb_recovery_timeout_sec=0.05,
    )
    with pytest.raises(OSError):
        await graph.neighbors(id="SPEC-01", tenant_id="t1")
    assert graph._breaker.state == "open"
    await asyncio.sleep(0.06)

    probe_task = asyncio.create_task(graph.neighbors(id="SPEC-01", tenant_id="t1"))
    await asyncio.sleep(0.01)
    probe_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await probe_task
    assert graph._breaker.state == "open"

    await asyncio.sleep(0.06)
    res = await graph.neighbors(id="SPEC-01", tenant_id="t1")
    assert res == []
    assert graph._breaker.state == "closed"

    # OtlpTelemetry exports DELTA histograms (temporality=1) and caps series keys at 256
    captured: list[dict[str, Any]] = []

    def _cap_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/metrics":
            captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"partialSuccess": {}})

    tel = OtlpTelemetry(
        service_name="engramory-test",
        endpoint="http://otel-collector.local:4318",
        enabled=True,
        transport=httpx.MockTransport(_cap_handler),
    )
    try:
        tel.record_histogram("engramory.mcp.request_duration_ms", 10.0, {"method": "tools/call"})
        assert await tel.flush() is True
        await asyncio.sleep(0.005)
        tel.record_histogram("engramory.mcp.request_duration_ms", 20.0, {"method": "tools/call"})
        assert await tel.flush() is True

        h1 = captured[0]["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]["histogram"]
        h2 = captured[1]["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]["histogram"]
        assert h1["aggregationTemporality"] == 1
        assert h2["aggregationTemporality"] == 1
        assert int(h2["dataPoints"][0]["startTimeUnixNano"]) >= int(
            h1["dataPoints"][0]["timeUnixNano"]
        )

        for i in range(300):
            tel.record_histogram("engramory.test.series", float(i), {"k": str(i)})
        assert len(tel.snapshot()["histograms"]) == 256
    finally:
        await tel.aclose()
