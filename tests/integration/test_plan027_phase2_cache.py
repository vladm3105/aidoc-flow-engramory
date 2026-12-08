"""Live PG18 + Valkey 8 integration tests for PLAN-027 Phase 2 (CHG-015 / pc-task-1452)."""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import AsyncMock

import pytest
import redis.asyncio as aioredis

from engramory.access.authz import ActorContext
from engramory.access.surface import AccessSurface, AuthzError
from engramory.adapters.dev.cache_valkey import ValkeyCacheAdapter
from engramory.core.memory_cache import l1_key, l1_sess_key, profile_key
from engramory.core.repository import Repository
from engramory.workers.distillation import reflect


def _mk_ctx(
    agent_id: str = "agent-cache",
    *,
    project_id: str = "proj-a",
    tenant_id: str = "t-cache",
    domain_id: str | None = "dom-a",
    scopes: frozenset[str] = frozenset({"agent", "project", "domain"}),
) -> ActorContext:
    return ActorContext(
        agent_id=agent_id,
        project_id=project_id,
        tenant_id=tenant_id,
        domain_id=domain_id,
        scopes=scopes,
    )


def _mock_llm(vec: list[float] | None = None, *, mem_type: str = "semantic") -> Any:
    llm = AsyncMock()
    llm.embed_model = "embed-test"
    v = vec or ([0.5] + [0.0] * 1535)
    llm.embed = AsyncMock(return_value=[v])
    chat_json = f'{{"memories":[{{"type":"{mem_type}","summary":"Valkey pooled cache note"}}]}}'
    llm.chat = AsyncMock(return_value=chat_json)
    return llm


@pytest.mark.asyncio
async def test_l1_near_realtime_visibility_isolation_and_cold_fallback(
    pg_dsn: str, valkey_url: str
) -> None:
    repo = Repository(pg_dsn)
    cache = ValkeyCacheAdapter(valkey_url)
    llm = _mock_llm()
    events = AsyncMock()
    events.publish = AsyncMock()
    surface = AccessSurface(repo, llm=llm, cache=cache, events=events)

    t_id = "t-l1-it"
    ctx_a = _mk_ctx("agent-1", project_id="proj-a", tenant_id=t_id, domain_id="dom-a")
    ctx_other_proj = _mk_ctx("agent-1", project_id="proj-b", tenant_id=t_id, domain_id="dom-a")
    ctx_other_dom = _mk_ctx("agent-1", project_id="proj-a", tenant_id=t_id, domain_id="dom-b")

    ep_id = await surface.memory_add(
        ctx_a,
        content="Zero-downtime Valkey failover checklist item",
        scope="project",
        brain_variant="v1",
        specializations=["valkey"],
        session_id="sess-99",
    )
    assert events.publish.await_count == 1
    assert events.publish.call_args.kwargs["topic"] == f"engramory.reflect.wake.{t_id}.agent-1"

    t0 = time.monotonic()
    hits = await surface.memory_search(
        ctx_a, "Valkey failover", scope="project", brain_variant="v1", specialization="valkey"
    )
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert elapsed_ms < 200.0  # local PG+Valkey budget; typically <20ms
    assert any(h.retrieval_id == f"ep-ret:{ep_id}" and h.memory_type == "episodic" for h in hits)

    # Strict cross-project, cross-domain, cross-variant, and include_recent_l1=False isolation
    assert await surface.memory_search(ctx_other_proj, "Valkey failover", scope="project") == []
    assert await surface.memory_search(ctx_other_dom, "Valkey failover", scope="domain") == []
    assert (
        await surface.memory_search(ctx_a, "Valkey failover", scope="project", brain_variant="v2")
        == []
    )
    assert (
        await surface.memory_search(
            ctx_a, "Valkey failover", scope="project", include_recent_l1=False
        )
        == []
    )

    # Cold-cache fallback after FLUSHDB still serves unreflected L1 episode from PostgreSQL
    raw = aioredis.Redis.from_url(valkey_url)
    await raw.flushdb()
    await raw.aclose()
    cold_hits = await surface.memory_search(ctx_a, "Valkey failover", scope="project")
    assert any(h.retrieval_id == f"ep-ret:{ep_id}" for h in cold_hits)
    recent_sess = await surface.memory_recent_episodes(ctx_a, scope="project", session_id="sess-99")
    assert any(r["episode_id"] == ep_id for r in recent_sess)

    # agent_space_offboard purges private scope='agent' episodes + Valkey L1/session + L3 profile
    ep_priv = await surface.memory_add(
        ctx_a, content="Private agent token rotation reminder", scope="agent", session_id="sess-99"
    )
    assert await cache.lrange(key=l1_key(t_id, "agent-1", "proj-a")) != []
    await surface.agent_profile_upsert(ctx_a, display_name="A1", domain_id="dom-a")
    assert (await surface.agent_profile_get(ctx_a)).display_name == "A1"
    await surface.agent_space_offboard(
        _mk_ctx(
            "agent-1",
            project_id="proj-a",
            tenant_id=t_id,
            domain_id="dom-a",
            scopes=frozenset({"agent", "project", "domain", "space"}),
        ),
        evidence_ref="CHG-015",
    )
    assert await cache.lrange(key=l1_key(t_id, "agent-1", "proj-a")) == []
    assert await cache.lrange(key=l1_sess_key(t_id, "agent-1", "sess-99")) == []
    assert await surface.memory_search(ctx_a, "Private agent token", scope="agent") == []
    assert not any(
        h.retrieval_id == f"ep-ret:{ep_priv}"
        for h in await surface.memory_search(ctx_a, "Private agent token", scope="project")
    )
    assert await cache.get(key=profile_key(t_id, "agent-1")) is None
    await cache.close()
    await repo.close()


@pytest.mark.asyncio
async def test_embed_cache_epoch_invalidation_authz_and_failopen(
    pg_dsn: str, valkey_url: str
) -> None:
    repo = Repository(pg_dsn)
    cache = ValkeyCacheAdapter(valkey_url)
    llm = _mock_llm()
    surface = AccessSurface(repo, llm=llm, cache=cache)
    t_id = "t-l2-it"
    ctx = _mk_ctx(
        "agent-2",
        project_id="proj-x",
        tenant_id=t_id,
        domain_id=None,
        scopes=frozenset({"agent", "project"}),
    )

    await surface.memory_add(ctx, content="Use bounded pools for 24x7 stability", scope="project")
    created = await reflect(repo, tenant_id=t_id, agent_id="agent-2", llm=llm, cache=cache)
    assert created == 1
    llm.embed.reset_mock()

    # Duplicate searches reuse both L2 read cache & Tier-2 float32 embedding (0 extra embed calls)
    h1 = await surface.memory_search(ctx, "bounded pools", scope="project")
    assert len(h1) == 1 and llm.embed.await_count == 1
    mid = h1[0].memory_id
    h2 = await surface.memory_search(ctx, "bounded pools", scope="project")
    assert len(h2) == 1 and h2[0].retrieval_id != h1[0].retrieval_id
    assert llm.embed.await_count == 1  # Zero extra embed HTTP calls!

    # Warm cache hit STILL runs authorize() and logs retrieval + audit rows
    denied_ctx = _mk_ctx(
        "agent-2", project_id="proj-x", tenant_id=t_id, domain_id=None, scopes=frozenset({"agent"})
    )
    with pytest.raises(AuthzError):
        await surface.memory_search(denied_ctx, "bounded pools", scope="space")

    # KB section search caches L0 hits + reuses float32 embedding
    await surface.knowledge_ingest(
        ctx,
        doc_id="DOC-CACHE",
        citation="s1",
        text="Valkey socket timeout 150ms",
        evidence_ref="CHG-015",
    )
    llm.embed.reset_mock()
    kb1 = await surface.knowledge_search(ctx, "socket timeout", scope="project")
    assert len(kb1) >= 1 and llm.embed.await_count == 1
    kb2 = await surface.knowledge_search(ctx, "socket timeout", scope="project")
    assert len(kb2) >= 1 and llm.embed.await_count == 1

    # Flush epoch key in Valkey -> never resurrects stale hits after forget()
    await surface.memory_forget(ctx, mid, reason="retired in test")
    raw = aioredis.Redis.from_url(valkey_url)
    await raw.flushdb()
    await raw.aclose()
    assert (
        await surface.memory_search(ctx, "bounded pools", scope="project", include_recent_l1=False)
        == []
    )

    # Unreachable Valkey degrades cleanly fail-open
    down_cache = ValkeyCacheAdapter("redis://127.0.0.1:1/0", socket_connect_timeout=0.05)
    down_surface = AccessSurface(repo, llm=llm, cache=down_cache)
    ep2 = await down_surface.memory_add(ctx, content="Fail-open direct PG write", scope="agent")
    down_hits = await down_surface.memory_search(ctx, "Fail-open", scope="agent")
    assert any(h.retrieval_id == f"ep-ret:{ep2}" for h in down_hits)
    await down_cache.close()
    await cache.close()
    await repo.close()
