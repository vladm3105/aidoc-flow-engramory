"""Live PG18 + Valkey 8 integration tests for PLAN-027 Phase 3 (CHG-016 / pc-task-1453)."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock

import psycopg
import pytest

from engramory.access.authz import ActorContext
from engramory.access.surface import AccessSurface
from engramory.adapters.dev.cache_valkey import ValkeyCacheAdapter
from engramory.adapters.dev.vector_pg import PgVectorAdapter
from engramory.core.models import Episode, GraphEntity, GraphRelation
from engramory.core.repository import Repository
from engramory.workers.distillation import consolidate, reflect


def _mk_ctx(
    agent_id: str = "agent-p3",
    *,
    project_id: str = "proj-p3",
    tenant_id: str = "t-p3",
    domain_id: str | None = "dom-p3",
    scopes: frozenset[str] = frozenset({"agent", "project", "domain"}),
) -> ActorContext:
    return ActorContext(
        agent_id=agent_id,
        project_id=project_id,
        tenant_id=tenant_id,
        domain_id=domain_id,
        scopes=scopes,
    )


def _mock_llm(vec: list[float] | None = None, *, summary: str = "Phase 3 GraphRAG memory") -> Any:
    llm = AsyncMock()
    llm.embed_model = "embed-test"
    v = vec or ([0.4] + [0.0] * 1535)
    llm.embed = AsyncMock(side_effect=lambda *, texts, model=None: [v for _ in texts])

    async def _chat(**kwargs: Any) -> str:
        await asyncio.sleep(0.05)
        msgs = kwargs.get("messages") or []
        items = json.loads(msgs[-1]["content"]) if len(msgs) > 1 else []
        out = [
            {
                "episode_id": str(it["episode_id"]),
                "summary": f"{summary}: {str(it.get('content', ''))[:80]}",
                "type": "semantic",
            }
            for it in items
        ]
        return json.dumps(out)

    llm.chat = AsyncMock(side_effect=_chat)
    return llm


@pytest.mark.asyncio
async def test_pg_concurrent_worker_leases_and_advisory_consolidate(
    pg_dsn: str, valkey_url: str
) -> None:
    repo = Repository(pg_dsn)
    cache = ValkeyCacheAdapter(valkey_url)
    llm = _mock_llm()

    try:
        ep = Episode(
            agent_id="agent-lease",
            project_id="proj-p3",
            domain_id="dom-p3",
            tenant_id="t-p3-lease",
            content_raw="Concurrent worker test episode",
            kind="lesson",
            metadata={"scope": "project"},
        )
        await repo.add_episode(ep)

        # Concurrent reflect with Valkey lease runs LLM chat once
        c1, c2 = await asyncio.gather(
            reflect(repo, tenant_id="t-p3-lease", agent_id="agent-lease", llm=llm, cache=cache),
            reflect(repo, tenant_id="t-p3-lease", agent_id="agent-lease", llm=llm, cache=cache),
        )
        assert sorted([c1, c2]) == [0, 1]
        assert llm.chat.await_count == 1

        # PostgreSQL distillation_leases fallback works when cache is None
        assert (
            await repo.acquire_distillation_lease(
                tenant_id="t-p3-lease", agent_id="agent-db-only", owner_id="w1", ttl_seconds=60
            )
            is True
        )
        assert (
            await repo.acquire_distillation_lease(
                tenant_id="t-p3-lease", agent_id="agent-db-only", owner_id="w2", ttl_seconds=60
            )
            is False
        )
        await repo.release_distillation_lease(
            tenant_id="t-p3-lease", agent_id="agent-db-only", owner_id="w1"
        )
        assert (
            await repo.acquire_distillation_lease(
                tenant_id="t-p3-lease", agent_id="agent-db-only", owner_id="w2", ttl_seconds=60
            )
            is True
        )

        # consolidate() uses short pg_try_advisory_xact_lock cleanly
        stats = await consolidate(
            repo, tenant_id="t-p3-lease", agent_id="agent-lease", scope="agent", cache=cache
        )
        assert stats.tenant_id == "t-p3-lease"
    finally:
        await cache.aclose()
        await repo.close()


@pytest.mark.asyncio
async def test_pg_l2_graphrag_isolation_sdd_exclusion_and_async_telemetry(pg_dsn: str) -> None:
    repo = Repository(pg_dsn)
    llm = _mock_llm(summary="GraphRAG linked architectural memory")
    surface = AccessSurface(repo, llm=llm)

    t_id = "t-p3-graph"
    ctx_a = _mk_ctx("agent-a", project_id="proj-a", tenant_id=t_id, domain_id="dom-a")
    ctx_b = _mk_ctx("agent-b", project_id="proj-b", tenant_id=t_id, domain_id="dom-a")

    try:
        # 1. Seed SDD entities (CHG-016 <- IPLAN-16 <- SPEC-03)
        await repo.upsert_graph_entity(
            GraphEntity(
                id="CHG-016",
                entity_type="CHG",
                name="CHG-016",
                tenant_id=t_id,
                domain_id="dom-a",
                properties={"scope": "project", "project_id": "proj-a"},
            )
        )
        await repo.upsert_graph_entity(
            GraphEntity(
                id="IPLAN-16",
                entity_type="IPLAN",
                name="IPLAN-16",
                tenant_id=t_id,
                domain_id="dom-a",
                properties={"scope": "project", "project_id": "proj-a"},
            )
        )
        await repo.upsert_graph_relation(
            GraphRelation(
                src_id="IPLAN-16",
                dst_id="CHG-016",
                rel_type="IMPLEMENTS",
                tenant_id=t_id,
                properties={"scope": "project", "project_id": "proj-a"},
            )
        )

        # 2. Add project-scoped event with OriginProvenance + private episode for agent-a
        await surface.memory_ingest_event(
            ctx_a,
            {
                "project": "proj-a",
                "domain_id": "dom-a",
                "producer": "agent-a",
                "kind": "execution.completed",
                "occurred_at": "2026-12-06T00:00:00Z",
                "payload_type": "task.result",
                "payload": {"status": "ok"},
                "summary": "Always verify migration 0014 RLS before cutover",
                "origin": {"repo": "proj-a", "chg_id": "CHG-016", "plan_id": "PLAN-027"},
            },
            scope="project",
        )
        await surface.memory_add(
            ctx_a,
            content="Private scratch thought only for agent-a",
            scope="agent",
        )
        created = await reflect(
            repo, tenant_id=t_id, agent_id="agent-a", llm=llm, vector=PgVectorAdapter(pg_dsn)
        )
        assert created == 2

        # 3. purge_stale_graph_entities preserves MEMORY nodes even when not in active_ids
        async with await psycopg.AsyncConnection.connect(pg_dsn) as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT set_config('app.tenant_id', %s, false)", (t_id,))
                await cur.execute(
                    "SELECT id FROM graph_entities WHERE tenant_id = %s AND entity_type = 'MEMORY'",
                    (t_id,),
                )
                projected_mem_ids = [str(r[0]) for r in await cur.fetchall()]
        assert len(projected_mem_ids) == 1
        purged = await repo.purge_stale_graph_entities(
            tenant_id=t_id, project_id="proj-a", active_ids=["CHG-016", "IPLAN-16"]
        )
        assert projected_mem_ids[0] not in purged

        # 4. blast_radius & context_slice exclude MEMORY nodes
        blast = await surface.blast_radius(ctx_a, doc_id="CHG-016", scope="project")
        assert [n["id"] for n in blast] == ["IPLAN-16"]

        # 5. memory_search(expand_graph=True) returns related_entities & flushes telemetry
        hits = await surface.memory_search(
            ctx_a,
            "GraphRAG linked architectural memory",
            scope="project",
            expand_graph=True,
            include_recent_l1=False,
        )
        assert len(hits) >= 1
        proj_hit = next(
            h for h in hits if (h.provenance.get("origin") or {}).get("chg_id") == "CHG-016"
        )
        related = proj_hit.provenance.get("related_entities", [])
        assert "CHG-016" in related
        assert surface._telemetry_batcher is not None
        assert surface._telemetry_batcher.pending_count() == len(hits)

        # Private scratch episode (scope='agent') was NOT projected into graph_entities
        async with await psycopg.AsyncConnection.connect(pg_dsn) as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT set_config('app.tenant_id', %s, false)", (t_id,))
                await cur.execute(
                    "SELECT count(*) FROM graph_entities "
                    "WHERE tenant_id = %s AND entity_type = 'MEMORY'",
                    (t_id,),
                )
                mem_node_count = int((await cur.fetchone())[0])
                assert mem_node_count == 1

        # Immediate memory_feedback flushes buffered retrieval + memory_usage_stats without KeyError
        await surface.memory_feedback(ctx_a, proj_hit.retrieval_id, "useful")
        assert surface._telemetry_batcher.pending_count() == 0

        async with await psycopg.AsyncConnection.connect(pg_dsn) as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT set_config('app.tenant_id', %s, false)", (t_id,))
                await cur.execute(
                    "SELECT retrieval_count FROM public.memory_usage_stats "
                    "WHERE tenant_id = %s AND memory_id = %s::uuid",
                    (t_id, proj_hit.memory_id),
                )
                row = await cur.fetchone()
                assert row is not None and int(row[0]) >= 1

        # Peer project/agent cannot see proj-a MEMORY node even on exact query match
        assert (
            await surface.memory_search(
                ctx_b, "GraphRAG linked architectural memory", scope="project"
            )
            == []
        )
    finally:
        await surface._close_telemetry()
        await repo.close()
