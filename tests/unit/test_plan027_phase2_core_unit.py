"""Unit tests for Phase 2A core cache codec/epoch/L1 helpers & pooled LiteLLMAdapter."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from engramory.adapters.dev.llm_litellm import MAX_RESPONSE_BYTES, LiteLLMAdapter
from engramory.core.memory_cache import (
    bump_epoch,
    deserialize_kb_sections,
    deserialize_kept_rows,
    deserialize_profile,
    emb_key,
    filter_l1_records,
    get_or_init_epoch,
    l0_kb_key,
    l1_key,
    l1_sess_key,
    l1_sessidx_key,
    l2_search_key,
    pack_embedding_f32,
    profile_key,
    publish_reflect_wake,
    purge_agent_l1,
    push_l1_episode,
    read_l1_episodes,
    sanitize_nats_token,
    serialize_kb_sections,
    serialize_kept_rows,
    serialize_profile,
    unpack_embedding_f32,
)
from engramory.core.models import AgentProfile, Episode, KBSection


class _FakeCache:
    """In-memory async fake implementing CachePort for fail-open/epoch unit testing."""

    def __init__(self, *, fail: bool = False) -> None:
        self.kv: dict[str, bytes] = {}
        self.lists: dict[str, list[bytes]] = {}
        self.sets: dict[str, set[str]] = {}
        self.fail = fail

    async def get(self, *, key: str) -> bytes | None:
        if self.fail:
            raise OSError("valkey down")
        return self.kv.get(key)

    async def set(self, *, key: str, value: bytes, ttl_seconds: int | None = None) -> None:
        del ttl_seconds
        if self.fail:
            raise OSError("valkey down")
        self.kv[key] = value

    async def delete(self, *, key: str) -> None:
        self.kv.pop(key, None)

    async def mget(self, *, keys: list[str] | tuple[str, ...]) -> list[bytes | None]:
        return [self.kv.get(k) for k in keys]

    async def incr(self, *, key: str) -> int:
        if self.fail:
            raise OSError("valkey down")
        val = int(self.kv.get(key, b"0").decode("ascii")) + 1
        self.kv[key] = str(val).encode("ascii")
        return val

    async def set_nx(self, *, key: str, value: bytes, ttl_seconds: int | None = None) -> bool:
        del ttl_seconds
        if self.fail:
            raise OSError("valkey down")
        if key in self.kv:
            return False
        self.kv[key] = value
        return True

    async def lpush_capped(self, *, key: str, value: bytes, max_len: int, ttl_seconds: int) -> None:
        del ttl_seconds
        if self.fail:
            raise OSError("valkey down")
        items = self.lists.setdefault(key, [])
        items.insert(0, value)
        del items[max_len:]

    async def lrange(self, *, key: str, start: int = 0, stop: int = -1) -> list[bytes]:
        if self.fail:
            raise OSError("valkey down")
        items = self.lists.get(key, [])
        end = len(items) if stop == -1 else stop + 1
        return items[start:end]

    async def expire(self, *, key: str, ttl_seconds: int) -> None:
        del key, ttl_seconds
        self.expired_calls = getattr(self, "expired_calls", 0) + 1

    async def sadd(
        self, *, key: str, members: list[str] | tuple[str, ...], ttl_seconds: int | None = None
    ) -> None:
        del ttl_seconds
        if self.fail:
            raise OSError("valkey down")
        self.sets.setdefault(key, set()).update(members)

    async def smembers(self, *, key: str) -> list[str]:
        return sorted(self.sets.get(key, set()))

    async def delete_many(self, *, keys: list[str] | tuple[str, ...]) -> int:
        deleted = 0
        for k in keys:
            if k in self.kv or k in self.lists or k in self.sets:
                deleted += 1
            self.kv.pop(k, None)
            self.lists.pop(k, None)
            self.sets.pop(k, None)
        return deleted

    async def ping(self) -> bool:
        return not self.fail

    async def close(self) -> None:
        return None


def test_embedding_f32_codec_and_hash_keys() -> None:
    vec = [float(i % 7) * 0.25 for i in range(1536)]
    raw = pack_embedding_f32(vec)
    assert raw is not None and len(raw) == 1536 * 4
    unpacked = unpack_embedding_f32(raw)
    assert unpacked is not None and len(unpacked) == 1536
    assert unpacked[0] == pytest.approx(vec[0], abs=1e-6)
    assert pack_embedding_f32([0.1, 0.2]) is None
    assert unpack_embedding_f32(b"short") is None
    assert emb_key("embed", 1536, "  Hello   WORLD ") == emb_key("embed", 1536, "hello world")
    assert l1_key("t:1", "a", "p") != l1_key("t", "1:a", "p")


@pytest.mark.asyncio
async def test_nonce_epoch_never_zero_and_resets_after_eviction() -> None:
    cache = _FakeCache()
    ep1 = await get_or_init_epoch(cache, "t-epoch")
    assert ep1 is not None and ep1 != "0" and int(ep1) > 0

    await bump_epoch(cache, "t-epoch")
    ep2 = await get_or_init_epoch(cache, "t-epoch")
    assert ep2 is not None and int(ep2) == int(ep1) + 1

    # Simulate key eviction/flush: fresh nonce seed differs cleanly from ep1 and is never '0'
    cache.kv.clear()
    ep3 = await get_or_init_epoch(cache, "t-epoch")
    assert ep3 is not None and ep3 != "0" and int(ep3) != int(ep1)

    # Non-numeric corrupted epoch is rejected and re-seeded; incr() == 0 skips expire()
    cache.kv[key_a_raw := list(cache.kv.keys())[0]] = b"not-an-int"
    ep4 = await get_or_init_epoch(cache, "t-epoch")
    assert ep4 is not None and ep4.isdigit() and ep4 != "0"

    class _ZeroIncrCache(_FakeCache):
        async def incr(self, *, key: str) -> int:
            del key
            return 0

    zc = _ZeroIncrCache()
    await bump_epoch(zc, "t-epoch")
    await bump_epoch(zc, "t-epoch")
    assert getattr(zc, "expired_calls", 0) == 0

    key_a = l2_search_key(
        tenant_id="t-epoch",
        epoch=ep2,
        agent_id="a1",
        project_id="p1",
        domain_id=None,
        scopes=("agent", "project"),
        brain_variant=None,
        specialization=None,
        memory_types=("semantic", "episodic"),
        k=8,
        token_budget=2000,
        expand_graph=False,
        query="postgres deadlock",
    )
    key_b = l2_search_key(
        tenant_id="t-epoch",
        epoch=ep3,
        agent_id="a1",
        project_id="p1",
        domain_id=None,
        scopes=("agent",),
        brain_variant=None,
        specialization=None,
        memory_types=None,
        k=8,
        token_budget=2000,
        expand_graph=False,
        query="postgres deadlock",
    )
    key_a_reordered = l2_search_key(
        tenant_id="t-epoch",
        epoch=ep2,
        agent_id="a1",
        project_id="p1",
        domain_id=None,
        scopes=("project", "agent"),
        brain_variant=None,
        specialization=None,
        memory_types=("episodic", "semantic"),
        k=8,
        token_budget=2000,
        expand_graph=False,
        query="postgres deadlock",
    )
    assert key_a != key_b and key_a == key_a_reordered
    assert l0_kb_key(
        tenant_id="t-epoch",
        epoch=ep2,
        agent_id="a1",
        project_id="p1",
        domain_id=None,
        scope="project",
        allowed_scopes=("project", "agent"),
        modality=None,
        expand_graph=False,
        graph_depth=1,
        limit=5,
        query="postgres deadlock",
    ).startswith("eng:l0k:")
    assert profile_key("t-epoch", "a1") != profile_key("t-epoch", "a2")
    del key_a_raw

    down_cache = _FakeCache(fail=True)
    assert await get_or_init_epoch(down_cache, "t-epoch") is None
    await bump_epoch(down_cache, "t-epoch")  # fail-open: no raise


@pytest.mark.asyncio
async def test_l1_push_filter_purge_and_wake_publish() -> None:
    cache = _FakeCache()
    ep = Episode(
        agent_id="agent-1",
        project_id="proj-1",
        domain_id="core",
        tenant_id="t1",
        kind="note",
        content_raw="Valkey pipelining cuts round trips cleanly",
        metadata={
            "scope": "project",
            "brain_variant": "qwen3",
            "specializations": ["valkey", "perf"],
        },
    )
    await push_l1_episode(cache, episode_id="ep-101", episode=ep, session_id="sess-42")
    assert (
        await read_l1_episodes(
            cache, tenant_id="t1", agent_id="agent-1", project_id="proj-1", limit=0
        )
        == []
    )
    main_items = await read_l1_episodes(
        cache, tenant_id="t1", agent_id="agent-1", project_id="proj-1"
    )
    sess_items = await read_l1_episodes(
        cache, tenant_id="t1", agent_id="agent-1", project_id="proj-1", session_id="sess-42"
    )
    assert len(main_items) == 1 and len(sess_items) == 1
    assert l1_sess_key("t1", "agent-1", "sess-42") in await cache.smembers(
        key=l1_sessidx_key("t1", "agent-1")
    )

    matched = filter_l1_records(
        main_items,
        tenant_id="t1",
        agent_id="agent-1",
        project_id="proj-1",
        domain_id="core",
        allowed_scopes=("agent", "project"),
        brain_variant="qwen3",
        specialization="valkey",
        query="valkey round trips",
    )
    assert len(matched) == 1 and matched[0][0]["episode_id"] == "ep-101"
    assert (
        filter_l1_records(
            main_items,
            tenant_id="t1",
            agent_id="agent-1",
            project_id="proj-other",
            domain_id="core",
            allowed_scopes=("agent", "project"),
        )
        == []
    )
    assert (
        filter_l1_records(
            main_items,
            tenant_id="t1",
            agent_id="agent-1",
            project_id="proj-1",
            domain_id="core",
            allowed_scopes=("agent",),
        )
        == []
    )

    assert (
        filter_l1_records(
            [
                {
                    **main_items[0],
                    "specializations": "valkey",
                    "ts": "invalid-ts",
                }
            ],
            tenant_id="t1",
            agent_id="agent-1",
            project_id="proj-1",
            domain_id="core",
            allowed_scopes=("agent", "project"),
            specialization="valkey",
        )
        == []
    )
    malformed_ts_match = filter_l1_records(
        [{**main_items[0], "ts": "invalid-ts"}],
        tenant_id="t1",
        agent_id="agent-1",
        project_id="proj-1",
        domain_id="core",
        allowed_scopes=("agent", "project"),
    )
    assert len(malformed_ts_match) == 1

    removed = await purge_agent_l1(cache, tenant_id="t1", agent_id="agent-1", project_id="proj-1")
    assert removed >= 2
    assert (
        await read_l1_episodes(
            cache, tenant_id="t1", agent_id="agent-1", project_id="proj-1", session_id="sess-42"
        )
        == []
    )

    published: list[tuple[str, dict[str, Any]]] = []

    class _Events:
        async def publish(self, *, topic: str, event: dict[str, Any]) -> None:
            published.append((topic, dict(event)))

    await publish_reflect_wake(
        _Events(),  # type: ignore[arg-type]  # reason: lightweight stub recording publish calls
        tenant_id="tenant/a.b",
        agent_id="agent*one",
        episode_id="ep-101",
    )
    assert published and published[0][0] == "engramory.reflect.wake.tenant_a_b.agent_one"
    assert sanitize_nats_token("...") == "default"


def test_serialization_round_trips() -> None:
    rows = [("m1", "summary", 0.91, {"episode_id": "ep-1"}, 4, "semantic", 0.91, 0.85)]
    dec = deserialize_kept_rows(serialize_kept_rows(rows))
    assert dec is not None and dec[0][0] == "m1" and dec[0][5] == "semantic"
    assert deserialize_kept_rows(b"bad-json") is None

    sec = KBSection(
        id="s1", doc_id="D1", citation="c1", text="runbook step", tenant_id="t1", project_id="p1"
    )
    sec_dec = deserialize_kb_sections(serialize_kb_sections([sec]))
    assert sec_dec is not None and sec_dec[0].doc_id == "D1"
    assert deserialize_kb_sections(b"{") is None

    prof = AgentProfile(
        agent_id="a1",
        tenant_id="t1",
        display_name="Dev",
        standing_preferences={"role": "dev"},
    )
    prof_dec = deserialize_profile(serialize_profile(prof))
    assert prof_dec is not None and prof_dec.display_name == "Dev"
    assert deserialize_profile(b"[]") is None


@pytest.mark.asyncio
async def test_litellm_pooled_client_reuse_aclose_and_errors() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.5] * 4}]})
        if request.url.path.endswith("/audio/transcriptions"):
            return httpx.Response(200, json={"text": "audio ok", "segments": []})
        return httpx.Response(503, text="upstream busy")

    adapter = LiteLLMAdapter(
        base_url="http://mock-proxy:4000/v1",
        default_embed_dims=4,
        transport=httpx.MockTransport(handler),
    )
    client_first = adapter._client()
    vecs = await adapter.embed(texts=["one"])
    tr = await adapter.transcribe_audio(audio_bytes=b"RIFFWAVE")
    assert vecs == [[0.5, 0.5, 0.5, 0.5]]
    assert tr["text"] == "audio ok"
    assert adapter._client() is client_first
    assert calls == 2

    with pytest.raises(httpx.HTTPStatusError):
        await adapter.chat(messages=[{"role": "user", "content": "hi"}])

    await adapter.aclose()
    assert adapter._clients == {}

    big_adapter = LiteLLMAdapter(
        base_url="http://mock-proxy:4000/v1",
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200, content=json.dumps({"ok": True}).encode() + b"x" * MAX_RESPONSE_BYTES
            )
        ),
    )
    with pytest.raises(RuntimeError, match="MAX_RESPONSE_BYTES"):
        await big_adapter._post_json("chat/completions", {"model": "chat", "messages": []})
    await big_adapter.close()


def test_litellm_sequential_event_loops_do_not_alias() -> None:
    import asyncio

    adapter = LiteLLMAdapter(
        base_url="http://mock-proxy:4000/v1",
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
        ),
    )

    async def _one_call() -> str:
        return await adapter.chat(messages=[{"role": "user", "content": "hi"}])

    assert asyncio.run(_one_call()) == "ok"
    assert asyncio.run(_one_call()) == "ok"
    asyncio.run(adapter.aclose())
