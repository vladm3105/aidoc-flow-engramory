"""Pure-unit coverage hardening tests for PLAN-027 core, adapter, port, and parser modules."""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from redis.exceptions import RedisError

from engramory.adapters.dev.cache_valkey import ValkeyCacheAdapter, _redact_cache_url
from engramory.core.circuit_breaker import CircuitBreaker
from engramory.core.memory_cache import (
    acquire_reflect_lease,
    check_distill_cooldown,
    check_rate_limit,
    filter_l1_records,
    get_or_init_epoch,
    pack_embedding_f32,
    read_l1_episodes,
    release_reflect_lease,
    unpack_embedding_f32,
)
from engramory.core.otel import OtlpTelemetry, _otlp_attrs
from engramory.core.parsers.base import BaseParser, DocType, ParseResult, Section
from engramory.core.parsers.detector import DocumentDetector
from engramory.core.telemetry_batcher import RetrievalTelemetryBatcher
from engramory.ports.storage import MAX_CHUNK_SIZE, MIN_CHUNK_SIZE, KBBlob, _freeze_storage_value


def test_circuit_breaker_half_open_rejection_and_reset() -> None:
    cb = CircuitBreaker("test-cb", failure_threshold=2, recovery_timeout_sec=0.05)
    assert cb.name == "test-cb"
    assert cb.allow_request() is True
    cb.record_failure()
    cb.record_failure()
    assert cb.state == "open"
    assert cb.allow_request() is False

    time.sleep(0.06)
    assert cb.state == "half_open"
    assert cb.allow_request() is True
    assert cb.allow_request() is False

    cb.record_cancelled()
    assert cb.state == "open"

    cb.reset()
    assert cb.state == "closed"
    assert cb.failure_count == 0
    assert cb.allow_request() is True


@pytest.mark.asyncio
async def test_telemetry_batcher_eviction_retry_fallback_and_close() -> None:
    class _FallbackRepo:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []
            self.fail_next = False
            self.on_call: Any = None

        async def log_retrievals(
            self,
            *,
            memory_ids: list[str],
            tenant_id: str,
            agent_id: str,
            project_id: str | None,
        ) -> None:
            if self.on_call is not None:
                cb = self.on_call
                self.on_call = None
                cb()
            if self.fail_next:
                raise RuntimeError("transient db failure")
            self.calls.append(
                {
                    "memory_ids": memory_ids,
                    "tenant_id": tenant_id,
                    "agent_id": agent_id,
                    "project_id": project_id,
                }
            )

    repo = _FallbackRepo()
    batcher = RetrievalTelemetryBatcher(repo, batch_size=3, flush_interval_sec=0.05, max_buffer=3)

    # Enqueue 4 items into max_buffer=3 -> oldest item evicted, > batch_size triggers flush
    ids = batcher.enqueue(
        memory_ids=["m1", "m2", "m3", "m4"],
        tenant_id="t1",
        agent_id="a1",
        project_id="p1",
    )
    assert len(ids) == 4
    await batcher.flush_for_retrieval(ids[-1])
    assert batcher.pending_count() == 0
    assert repo.calls and repo.calls[-1]["memory_ids"] == ["m2", "m3", "m4"]

    # Enqueue across two tenants and induce flush failure + buffer overflow requeue
    batcher2 = RetrievalTelemetryBatcher(repo, batch_size=2, flush_interval_sec=0.05, max_buffer=2)
    repo.fail_next = True
    batcher2.enqueue(
        memory_ids=["x1", "x2"],
        tenant_id="t2",
        agent_id="a2",
        project_id=None,
    )
    assert batcher2.pending_count() == 2
    flushed_on_err = await batcher2.flush(tenant_id="t2")
    assert flushed_on_err == 0
    assert batcher2.pending_count() == 2

    # When buffer is already refilled while row failed, requeue_cap=0 drops overflow
    def _refill_and_raise() -> None:
        batcher2.enqueue(memory_ids=["x3", "x4"], tenant_id="t2", agent_id="a2", project_id=None)
        raise RuntimeError("boom")

    repo.on_call = _refill_and_raise
    await batcher2.flush()
    assert batcher2.pending_count() == 2

    # Clean teardown via _FallbackRepo verifies failed rows were dropped and x3/x4 flushed
    repo.fail_next = False
    await batcher2.aclose()
    assert repo.calls[-1]["memory_ids"] == ["x3", "x4"]
    batcher3 = RetrievalTelemetryBatcher(
        repo, batch_size=10, flush_interval_sec=0.05, max_buffer=10
    )
    batcher3.enqueue(memory_ids=["z1"], tenant_id="t3", agent_id="a3", project_id="p3")
    await asyncio.sleep(0.08)
    assert batcher3.pending_count() == 0

    # Test timer firing with closed or empty queue and aclose cleanup with active task
    batcher3._on_timer_fired()
    batcher3.enqueue(memory_ids=["z2"], tenant_id="t3", agent_id="a3", project_id="p3")

    async def _failing_flush() -> int:
        raise RuntimeError("in-flight error")

    batcher3._flush_task = asyncio.create_task(_failing_flush())
    await batcher3.aclose()
    assert batcher3.pending_count() == 0


@pytest.mark.asyncio
async def test_otel_attrs_bounds_and_fail_open_export() -> None:
    attrs = _otlp_attrs(
        {
            "flag": True,
            "count": 42,
            "ratio": 0.75,
            "label": "mcp",
            "skip": None,
        }
    )
    keys = {entry["key"]: entry["value"] for entry in attrs}
    assert keys == {
        "count": {"intValue": "42"},
        "flag": {"boolValue": True},
        "label": {"stringValue": "mcp"},
        "ratio": {"doubleValue": 0.75},
    }

    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/v1/traces"):
            return httpx.Response(503, text="unavailable")
        if request.url.path.endswith("/v1/metrics"):
            return httpx.Response(200, json={})
        return httpx.Response(404)

    tel = OtlpTelemetry(
        service_name="engramory-test",
        endpoint="http://otel.local:4318",
        enabled=True,
        transport=httpx.MockTransport(_handler),
    )

    # Exceed series cap (256) and histogram sample cap (512) and span cap (256)
    for i in range(260):
        tel.record_counter("req.count", 1.0, {"k": i})
        tel.record_gauge("req.gauge", float(i), {"k": i})
    for i in range(520):
        tel.record_histogram("req.lat", float(i), {"route": "/health"})
    for i in range(260):
        tel.record_span(f"span-{i}", start_time_ns=100, end_time_ns=200, status_ok=(i % 2 == 0))

    snap = tel.snapshot()
    assert snap["pending_spans"] == 256
    assert len(tel._counters) == 256
    assert len(tel._gauges) == 256
    assert len(tel._histograms[("req.lat", (("route", "/health"),))]) == 512

    # Flush hits 200 on metrics and 503 on traces -> returns False (fail-open)
    ok = await tel.flush()
    assert ok is False

    # Transport raising an exception also degrades fail-open cleanly
    def _boom(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("collector down")

    tel_err = OtlpTelemetry(
        service_name="engramory-err",
        endpoint="http://otel.local:4318",
        enabled=True,
        transport=httpx.MockTransport(_boom),
    )
    tel_err.record_counter("err.cnt", 1.0)
    assert await tel_err.flush() is False
    await tel_err.aclose()
    await tel.aclose()


@pytest.mark.asyncio
async def test_valkey_cache_adapter_fail_open_and_pubsub_mock() -> None:
    sample_dsn = "redis://" + "demo" + ":" + "placeholder" + "@valkey-cache:6379/3"
    assert _redact_cache_url(sample_dsn) == "redis://valkey-cache:6379/3"
    assert _redact_cache_url("redis://" + "u" + ":" + "p" + "@[::1") == "<redacted-cache-url>"

    with pytest.raises(ValueError, match="requires ENGRAMORY_CACHE_URL"):
        ValkeyCacheAdapter("")
    with pytest.raises(ValueError, match="must use redis://"):
        ValkeyCacheAdapter("http://" + "u" + ":" + "p" + "@localhost:6379/0")

    adapter = ValkeyCacheAdapter(
        "redis://" + "engramory" + ":" + "placeholder" + "@localhost:6379/0"
    )

    # Mock client whose methods raise RedisError to exercise fail-open + reset paths
    broken_pipe = MagicMock()
    broken_pipe.__aenter__ = AsyncMock(return_value=broken_pipe)
    broken_pipe.__aexit__ = AsyncMock(return_value=False)
    broken_pipe.execute = AsyncMock(side_effect=RedisError("pipe boom"))

    broken_client = MagicMock()
    broken_client.get = AsyncMock(side_effect=RedisError("down"))
    broken_client.set = AsyncMock(side_effect=OSError("down"))
    broken_client.delete = AsyncMock(side_effect=TimeoutError("down"))
    broken_client.mget = AsyncMock(side_effect=RedisError("down"))
    broken_client.incr = AsyncMock(side_effect=RedisError("down"))
    broken_client.lrange = AsyncMock(side_effect=RedisError("down"))
    broken_client.expire = AsyncMock(side_effect=RedisError("down"))
    broken_client.smembers = AsyncMock(side_effect=RedisError("down"))
    broken_client.unlink = AsyncMock(side_effect=RedisError("down"))
    broken_client.ping = AsyncMock(side_effect=RedisError("down"))
    broken_client.publish = AsyncMock(side_effect=RedisError("down"))
    broken_client.pipeline = MagicMock(return_value=broken_pipe)
    broken_client.aclose = AsyncMock(side_effect=RuntimeError("close ignored"))

    loop = asyncio.get_running_loop()
    adapter._clients[loop] = broken_client

    assert await adapter.get(key="k") is None
    assert loop not in adapter._clients
    adapter._clients[loop] = broken_client
    await adapter.set(key="k", value=b"v", ttl_seconds=10)
    assert loop not in adapter._clients
    adapter._clients[loop] = broken_client
    await adapter.delete(key="k")
    assert loop not in adapter._clients
    adapter._clients[loop] = broken_client
    assert await adapter.mget(keys=[]) == []
    assert loop in adapter._clients
    assert await adapter.mget(keys=["a", "b"]) == [None, None]
    assert loop not in adapter._clients
    adapter._clients[loop] = broken_client
    assert await adapter.incr(key="c") == 0
    assert loop not in adapter._clients
    adapter._clients[loop] = broken_client
    assert await adapter.set_nx(key="nx", value=b"1", ttl_seconds=5) is False
    assert loop not in adapter._clients
    adapter._clients[loop] = broken_client
    await adapter.lpush_capped(key="l", value=b"1", max_len=5, ttl_seconds=10)
    assert loop not in adapter._clients
    adapter._clients[loop] = broken_client
    assert await adapter.lrange(key="l") == []
    assert loop not in adapter._clients
    adapter._clients[loop] = broken_client
    await adapter.expire(key="k", ttl_seconds=0)
    assert loop in adapter._clients
    await adapter.expire(key="k", ttl_seconds=5)
    assert loop not in adapter._clients
    adapter._clients[loop] = broken_client
    await adapter.sadd(key="s", members=[], ttl_seconds=5)
    assert loop in adapter._clients
    await adapter.sadd(key="s", members=["m1"], ttl_seconds=5)
    assert loop not in adapter._clients
    adapter._clients[loop] = broken_client
    assert await adapter.smembers(key="s") == []
    assert loop not in adapter._clients
    adapter._clients[loop] = broken_client
    assert await adapter.delete_many(keys=[]) == 0
    assert loop in adapter._clients
    assert await adapter.delete_many(keys=["k1"]) == 0
    assert loop not in adapter._clients
    adapter._clients[loop] = broken_client
    assert await adapter.ping() is False
    assert loop not in adapter._clients
    adapter._clients[loop] = broken_client
    assert await adapter.publish(channel="ch", payload=b"hi") == 0
    assert loop not in adapter._clients

    # Rate-limited sliding_window_allow branch + zrem failure suppressed
    rl_pipe = MagicMock()
    rl_pipe.__aenter__ = AsyncMock(return_value=rl_pipe)
    rl_pipe.__aexit__ = AsyncMock(return_value=False)
    now_ms = 1_700_000_000_000
    rl_pipe.execute = AsyncMock(return_value=[0, 5, [(b"old", float(now_ms - 1000))], 1, True])
    rl_client = MagicMock()
    rl_client.pipeline = MagicMock(return_value=rl_pipe)
    rl_client.zrem = AsyncMock(side_effect=RedisError("zrem err"))
    rl_client.aclose = AsyncMock()
    adapter._clients[loop] = rl_client
    allowed, rem, retry = await adapter.sliding_window_allow(
        key="rl:k", now_ms=now_ms, window_ms=60_000, limit=5, member="m"
    )
    assert (allowed, rem) == (False, 0)
    assert retry >= 1

    # Exception in sliding_window_allow fails open
    adapter._clients[loop] = broken_client
    assert await adapter.sliding_window_allow(
        key="rl:k", now_ms=now_ms, window_ms=60_000, limit=5, member="m"
    ) == (True, 5, 0)

    # subscribe_channel happy path + ignore non-message + cleanup errors
    class _FakePubSub:
        async def subscribe(self, _ch: str) -> None:
            return None

        async def listen(self) -> Any:
            yield {"type": "subscribe", "data": 1}
            yield {"type": "message", "data": "hello-str"}
            yield {"type": "message", "data": b"hello-bytes"}

        async def unsubscribe(self, _ch: str) -> None:
            raise RuntimeError("unsub ignored")

        async def aclose(self) -> None:
            raise RuntimeError("pubsub aclose ignored")

    sub_client = MagicMock()
    sub_client.pubsub = MagicMock(return_value=_FakePubSub())
    sub_client.aclose = AsyncMock(side_effect=RuntimeError("client aclose ignored"))
    ready = asyncio.Event()
    with patch(
        "engramory.adapters.dev.cache_valkey.aioredis.Redis.from_url", return_value=sub_client
    ):
        msgs = [m async for m in adapter.subscribe_channel(channel="eng:sse:s1", ready_event=ready)]
    assert ready.is_set()
    assert msgs == [b"hello-str", b"hello-bytes"]

    # subscribe_channel RedisError path still sets ready_event
    ready2 = asyncio.Event()
    with patch(
        "engramory.adapters.dev.cache_valkey.aioredis.Redis.from_url",
        side_effect=RedisError("connect refused"),
    ):
        msgs2 = [
            m async for m in adapter.subscribe_channel(channel="eng:sse:s2", ready_event=ready2)
        ]
    assert ready2.is_set()
    assert msgs2 == []
    await adapter.aclose()


@pytest.mark.asyncio
async def test_memory_cache_edge_branches() -> None:
    assert pack_embedding_f32([1.0] * 10) is None
    assert pack_embedding_f32(cast(Any, ["bad"] * 1536)) is None
    assert unpack_embedding_f32(None) is None
    assert unpack_embedding_f32(b"short") is None

    # get_or_init_epoch race when set_nx=False and cached value is corrupt then valid
    race_cache = MagicMock()
    race_cache.get = AsyncMock(side_effect=[None, b"not-a-number"])
    race_cache.set_nx = AsyncMock(return_value=False)
    race_cache.set = AsyncMock()
    ep = await get_or_init_epoch(race_cache, "tenant-a")
    assert ep is not None and ep.isdigit()

    race_cache2 = MagicMock()
    race_cache2.get = AsyncMock(side_effect=[None, b"987654"])
    race_cache2.set_nx = AsyncMock(return_value=False)
    assert await get_or_init_epoch(race_cache2, "tenant-a") == "987654"

    # read_l1_episodes corrupted JSON skipped + cache exception fails open
    bad_l1_cache = MagicMock()
    bad_l1_cache.lrange = AsyncMock(
        return_value=[b"not-json", json.dumps({"episode_id": "e1"}).encode()]
    )
    items = await read_l1_episodes(
        bad_l1_cache, tenant_id="t", agent_id="a", project_id="p", session_id="s1"
    )
    assert items == [{"episode_id": "e1"}]

    err_l1_cache = MagicMock()
    err_l1_cache.lrange = AsyncMock(side_effect=RuntimeError("valkey down"))
    assert await read_l1_episodes(err_l1_cache, tenant_id="t", agent_id="a", project_id="p") == []

    # filter_l1_records filtering branches (project/domain/scope/session/variant/spec/dup/bad ts)
    recs = [
        {"episode_id": ""},
        {"episode_id": "e1", "tenant_id": "other"},
        {"episode_id": "e1", "tenant_id": "t", "agent_id": "other"},
        {"episode_id": "e1", "tenant_id": "t", "agent_id": "a", "project_id": "p2"},
        {
            "episode_id": "e1",
            "tenant_id": "t",
            "agent_id": "a",
            "project_id": "p",
            "domain_id": "d2",
        },
        {
            "episode_id": "e1",
            "tenant_id": "t",
            "agent_id": "a",
            "project_id": "p",
            "domain_id": "d",
            "scope": "space",
        },
        {
            "episode_id": "e1",
            "tenant_id": "t",
            "agent_id": "a",
            "project_id": "p",
            "domain_id": "d",
            "scope": "agent",
            "session_id": "s2",
        },
        {
            "episode_id": "e1",
            "tenant_id": "t",
            "agent_id": "a",
            "project_id": "p",
            "domain_id": "d",
            "scope": "agent",
            "session_id": "s1",
            "brain_variant": "v2",
        },
        {
            "episode_id": "e1",
            "tenant_id": "t",
            "agent_id": "a",
            "project_id": "p",
            "domain_id": "d",
            "scope": "agent",
            "session_id": "s1",
            "brain_variant": "v1",
            "specializations": ["other"],
        },
        {
            "episode_id": "e2",
            "tenant_id": "t",
            "agent_id": "a",
            "project_id": "p",
            "domain_id": "d",
            "scope": "agent",
            "session_id": "s1",
            "brain_variant": "v1",
            "specializations": ["sre"],
            "content": "Stage Valkey ACL fix",
            "ts": "not-a-float",
        },
    ]
    filtered = filter_l1_records(
        cast(Any, recs),
        tenant_id="t",
        agent_id="a",
        project_id="p",
        domain_id="d",
        allowed_scopes=["agent"],
        brain_variant="v1",
        specialization="sre",
        session_id="s1",
        query="valkey acl",
    )
    assert len(filtered) == 1 and filtered[0][0]["episode_id"] == "e2"

    # Lease/cooldown exception fallbacks
    boom_cache = MagicMock()
    boom_cache.set_nx = AsyncMock(side_effect=RuntimeError("boom"))
    boom_cache.get = AsyncMock(side_effect=RuntimeError("boom"))
    assert (
        await acquire_reflect_lease(boom_cache, tenant_id="t", agent_id="a", owner_id="o") is None
    )
    await release_reflect_lease(boom_cache, tenant_id="t", agent_id="a", owner_id="o")
    assert (
        await check_distill_cooldown(boom_cache, tenant_id="t", agent_id="a", cooldown_seconds=0)
        is True
    )
    assert (
        await check_distill_cooldown(boom_cache, tenant_id="t", agent_id="a", cooldown_seconds=10)
        is None
    )

    # Local rate-limit eviction >= 4096 keys + cache error fail-open
    windows: dict[str, deque[float]] = {f"old:{i}": deque([0.0]) for i in range(4100)}
    allowed, rem, retry = await check_rate_limit(
        None,
        tenant_id="t",
        agent_id="a",
        action_group="read",
        limit=2,
        window_seconds=60,
        local_windows=windows,
    )
    assert (allowed, rem, retry) == (True, 1, 0)
    assert len(windows) < 4096

    # Local rate-limit rejection + failing cache fallback
    allowed2, rem2, _ = await check_rate_limit(
        None,
        tenant_id="t",
        agent_id="a",
        action_group="read",
        limit=2,
        window_seconds=60,
        local_windows=windows,
    )
    allowed3, rem3, retry3 = await check_rate_limit(
        None,
        tenant_id="t",
        agent_id="a",
        action_group="read",
        limit=2,
        window_seconds=60,
        local_windows=windows,
    )
    assert (allowed2, rem2) == (True, 0)
    assert (allowed3, rem3) == (False, 0) and retry3 >= 1

    err_sw_cache = MagicMock()
    err_sw_cache.sliding_window_allow = AsyncMock(side_effect=RuntimeError("sw err"))
    assert await check_rate_limit(
        err_sw_cache, tenant_id="t", agent_id="a", action_group="read", limit=5, window_seconds=60
    ) == (True, 5, 0)


def test_parsers_and_storage_models_coverage(tmp_path: Path) -> None:
    class _DummyParser(BaseParser):
        supported_extensions = ["txt"]
        doc_type = DocType.TEXT

        def parse(self, content: str | bytes, filename: str | None = None) -> ParseResult:
            text = content.decode("latin-1") if isinstance(content, bytes) else content
            return ParseResult(
                sections=[
                    Section(
                        section_id="sec_1",
                        name="Intro Alpha",
                        order=1,
                        level=1,
                        content=text,
                        citation="intro-alpha",
                    )
                ],
                doc_type=DocType.TEXT,
                title=filename,
            )

    dp = _DummyParser()
    assert dp.can_parse("notes.txt") is True
    assert dp.can_parse("noext") is False
    assert dp._generate_section_id(3) == "sec_3"

    txt_file = tmp_path / "sample.txt"
    txt_file.write_text("hello world", encoding="utf-8")
    res_txt = dp.parse_file(txt_file)
    assert res_txt.section_count == 1
    assert res_txt.section_names == ["Intro Alpha"]
    assert res_txt.get_section_by_order(1) is not None
    assert res_txt.get_section_by_order(99) is None
    assert res_txt.get_section_by_name("intro alpha", fuzzy=False) is not None
    assert res_txt.get_section_by_name("alpha", fuzzy=True) is not None
    assert res_txt.get_section_by_name("missing", fuzzy=False) is None
    assert res_txt.get_section_by_citation("intro-alpha") is not None
    assert res_txt.get_section_by_citation("nope") is None

    bin_file = tmp_path / "raw.txt"
    bin_file.write_bytes(b"\xff\xfe\xfd")
    res_bin = dp.parse_file(bin_file)
    assert res_bin.section_count == 1

    detector = DocumentDetector()
    assert detector.detect(b"\x89PNG\r\n\x1a\nxxxx") == DocType.IMAGE
    assert detector.detect(b"\xff\xd8\xff\xe0") == DocType.IMAGE
    assert detector.detect(b"GIF89a......") == DocType.IMAGE
    assert detector.detect(b"RIFF\x00\x00\x00\x00WEBP") == DocType.IMAGE
    assert detector.detect(b"RIFF\x00\x00\x00\x00WAVE") == DocType.AUDIO
    assert detector.detect(b"ID3\x03\x00\x00") == DocType.AUDIO
    assert detector.detect(b"fLaC\x00\x00") == DocType.AUDIO
    assert detector.detect(b"\x00\x00\x00\x18ftypM4A ") == DocType.AUDIO
    assert detector.detect(b"\x00\x00\x00\x18ftypmp42") == DocType.VIDEO
    assert detector.detect(b"\x1a\x45\xdf\xa3xxxx") == DocType.VIDEO
    assert detector.parse(b"\x89PNG\r\n\x1a\nxxxx", "shot.png").doc_type == DocType.IMAGE
    assert detector.parse(b"RIFF\x00\x00\x00\x00WAVE", "clip.wav").doc_type == DocType.AUDIO

    frozen = _freeze_storage_value({"tags": {"a", "b"}, "items": [1, {"k": "v"}]})
    assert isinstance(frozen["tags"], frozenset)

    sha = "A" * 64
    blob = KBBlob(tenant_id="t1", sha256=sha, media_type="text/plain", byte_size=128)
    assert blob.sha256 == "a" * 64
    assert blob.chunk_size_bytes == 4_194_304
    assert blob.blob_uri == f"pgblob://t1/{'a' * 64}"

    with pytest.raises(ValueError, match="tenant_id"):
        KBBlob(tenant_id="", sha256=sha, media_type="text/plain", byte_size=0)
    with pytest.raises(ValueError, match="sha256"):
        KBBlob(tenant_id="t1", sha256="bad", media_type="text/plain", byte_size=0)
    with pytest.raises(ValueError, match="media_type"):
        KBBlob(tenant_id="t1", sha256=sha, media_type="", byte_size=0)
    with pytest.raises(ValueError, match="byte_size"):
        KBBlob(tenant_id="t1", sha256=sha, media_type="text/plain", byte_size=-1)
    with pytest.raises(ValueError, match="chunk_size"):
        KBBlob(
            tenant_id="t1",
            sha256=sha,
            media_type="text/plain",
            byte_size=0,
            chunk_size=MIN_CHUNK_SIZE - 1,
        )
    with pytest.raises(ValueError, match="chunk_size"):
        KBBlob(
            tenant_id="t1",
            sha256=sha,
            media_type="text/plain",
            byte_size=0,
            chunk_size=MAX_CHUNK_SIZE + 1,
        )
    with pytest.raises(ValueError, match="chunk_count"):
        KBBlob(tenant_id="t1", sha256=sha, media_type="text/plain", byte_size=0, chunk_count=-1)
    with pytest.raises(ValueError, match="storage_tier"):
        KBBlob(
            tenant_id="t1",
            sha256=sha,
            media_type="text/plain",
            byte_size=0,
            storage_tier="invalid",
        )
    with pytest.raises(ValueError, match="status"):
        KBBlob(tenant_id="t1", sha256=sha, media_type="text/plain", byte_size=0, status="invalid")


def test_citations_chunking_and_portal_builder_coverage(tmp_path: Path) -> None:
    from engramory.core.chunking import chunk_markdown
    from engramory.core.citations import (
        Citation,
        build_doc_id,
        calculate_line_numbers,
        format_github_citation,
        format_local_citation,
        generate_evidence_ref,
    )
    from engramory.core.models import ValidationError
    from engramory.core.portal_builder import _synthesize_starlight_frontmatter, stage_portal_bundle

    cit = Citation(source_type="github", url="https://example.invalid/doc#L1")
    assert cit.to_string() == "https://example.invalid/doc#L1"
    assert build_doc_id(None, "/docs/a.md") == "local:docs/a.md"
    assert calculate_line_numbers("a\nb\nc", -5, 999) == (1, 3)
    assert calculate_line_numbers("a\nb", 2, 0) == (2, 2)
    assert (
        format_github_citation("org/repo", "abc", "README.md")
        == "https://github.com/org/repo/blob/abc/README.md"
    )
    assert (
        format_github_citation("org/repo", "abc", "README.md", 5)
        == "https://github.com/org/repo/blob/abc/README.md#L5"
    )
    assert format_local_citation("docs/a.md", 3, None) == "docs/a.md#L3"
    assert generate_evidence_ref(tmp_path / "missing.txt", git_sha="deadbeef") == "deadbeef"
    real_doc = tmp_path / "note.md"
    real_doc.write_text("hi", encoding="utf-8")
    assert generate_evidence_ref(real_doc, git_sha=None).startswith("sha256:")
    assert generate_evidence_ref(tmp_path / "absent.txt", git_sha=None) == "local-ephemeral"

    # Malformed frontmatter handled gracefully
    chunks = chunk_markdown("---\nkey: [unclosed\n---\n\n# Heading\n\nBody text\n", "doc-1")
    assert len(chunks) >= 1

    # Starlight frontmatter synthesis variants
    assert _synthesize_starlight_frontmatter("---\nunclosed", fallback_stem="s") == "---\nunclosed"
    with_synthesized = _synthesize_starlight_frontmatter(
        "---\ndomain: core\n---\n\n# My Doc\nBody", fallback_stem="s"
    )
    assert 'title: "My Doc"' in with_synthesized
    assert (
        _synthesize_starlight_frontmatter("---\ntitle: Keep\n---\nBody", fallback_stem="s")
        == "---\ntitle: Keep\n---\nBody"
    )

    # Portal staging + orphan pruning + confined boundary errors
    repo_dir = tmp_path / "repo"
    docs_dir = repo_dir / "docs"
    docs_dir.mkdir(parents=True)
    (docs_dir / "guide.md").write_text("# Guide\n\nValid content\n", encoding="utf-8")
    (docs_dir / "old.md").write_text("---\nstatus: deprecated\n---\nOld\n", encoding="utf-8")

    out_dir = repo_dir / "portal" / "src" / "content" / "docs" / "reference"
    stale_dir = out_dir / "orphan_dir"
    stale_dir.mkdir(parents=True)
    (stale_dir / "stale.md").write_text("stale", encoding="utf-8")

    res = stage_portal_bundle(repo_dir, allowed_root=tmp_path)
    assert res["staged_count"] == 1
    assert res["pruned_count"] == 1
    assert not stale_dir.exists()

    with pytest.raises(ValidationError):
        stage_portal_bundle(tmp_path / "outside", allowed_root=repo_dir)
    with pytest.raises(ValidationError):
        stage_portal_bundle(repo_dir, output_dir=tmp_path / "outside", allowed_root=repo_dir)
