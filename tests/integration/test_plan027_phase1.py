"""Real PG18 integration tests for PLAN-027 Phase 1 (pc-task-1451 / CHG-014)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import psycopg
import pytest
import pytest_asyncio

from engramory.access.authz import ActorContext
from engramory.access.surface import AccessSurface
from engramory.core.models import Episode, Memory, ValidationError
from engramory.core.repository import Repository
from engramory.workers.distillation import reflect

pytestmark = pytest.mark.asyncio

MIGRATIONS = Path(__file__).resolve().parents[2] / "db" / "migrations"


@pytest_asyncio.fixture
async def repo(pg_dsn: str) -> AsyncIterator[Repository]:
    r = Repository(pg_dsn)
    try:
        yield r
    finally:
        await r.close()


def _vec(val: float = 0.05) -> list[float]:
    vec = [0.0] * 1536
    vec[0] = val
    return vec


async def test_migration_0014_down_reapply_and_dual_rls(
    pg_dsn: str,
    pg_app_dsn: str,
    pg_worker_dsn: str,
) -> None:
    """Verify 0014 backfill before FORCE RLS, non-owner RLS, and clean rollback."""
    up_sql = (MIGRATIONS / "0014_episode_index_and_usage_stats.sql").read_text()
    down_sql = (MIGRATIONS / "down" / "0014_episode_index_and_usage_stats.sql").read_text()

    super_repo = Repository(pg_dsn)
    app_repo = Repository(pg_app_dsn)
    worker_repo = Repository(pg_worker_dsn)

    try:
        mem_id = await super_repo.upsert_memory(
            Memory(
                tenant_id="t-m14-a",
                agent_id="a-m14",
                project_id="p-m14",
                scope="agent",
                type="semantic",
                content_raw="m14 usage backfill",
                summary="m14 usage backfill",
                embedding_model="none/interim-reflect",
                provenance={"episode_id": "ep-m14-1", "brain_variant": "default"},
            )
        )
        await super_repo.log_retrievals(
            memory_ids=[mem_id],
            tenant_id="t-m14-a",
            agent_id="a-m14",
            project_id="p-m14",
        )

        with psycopg.connect(pg_dsn, autocommit=True) as conn:
            conn.execute(down_sql)
            conn.execute(up_sql)
            conn.execute(up_sql)  # idempotent re-run
            row = conn.execute(
                "SELECT retrieval_count FROM public.memory_usage_stats "
                "WHERE tenant_id = %s AND memory_id = %s",
                ("t-m14-a", mem_id),
            ).fetchone()
            assert row is not None and int(row[0]) >= 1

        # Non-owner engramory_app sees only its own tenant rows under FORCE RLS.
        async with app_repo._conn(tenant_id="t-m14-a") as app_conn:
            seen_a = await (
                await app_conn.execute("SELECT tenant_id FROM public.memory_usage_stats")
            ).fetchall()
            assert seen_a and all(r["tenant_id"] == "t-m14-a" for r in seen_a)
            await app_conn.execute(
                """
                INSERT INTO public.distillation_leases (tenant_id, agent_id, owner_id, expires_at)
                VALUES ('t-m14-a', 'a-m14', 'worker-1', now() + interval '60 seconds')
                ON CONFLICT (tenant_id, agent_id) DO UPDATE SET owner_id = EXCLUDED.owner_id
                """
            )

        async with app_repo._conn(tenant_id="t-m14-other") as other_conn:
            seen_other = await (
                await other_conn.execute(
                    "SELECT tenant_id FROM public.distillation_leases WHERE tenant_id = 't-m14-a'"
                )
            ).fetchall()
            assert seen_other == []

        # Non-owner engramory_worker with worker_sweep=True can inspect across tenants.
        async with worker_repo._conn(worker_sweep=True) as sweep_conn:
            swept = await (
                await sweep_conn.execute(
                    "SELECT tenant_id FROM public.distillation_leases WHERE tenant_id = 't-m14-a'"
                )
            ).fetchall()
            assert len(swept) == 1
    finally:
        await super_repo.close()
        await app_repo.close()
        await worker_repo.close()


async def test_episode_index_variant_uniqueness_and_explain(repo: Repository) -> None:
    """EXPLAIN uses episode_id index and uq_memories_episode_variant isolates variants."""
    ep_id = await repo.add_episode(
        Episode(
            agent_id="a-idx",
            project_id="p-idx",
            tenant_id="t-idx",
            kind="note",
            content_raw="Episode indexed lookup test",
        )
    )
    await repo.upsert_memory(
        Memory(
            tenant_id="t-idx",
            agent_id="a-idx",
            project_id="p-idx",
            scope="agent",
            type="episodic",
            content_raw="Episode indexed lookup test",
            summary="Variant default",
            embedding_model="none/interim-reflect",
            provenance={"episode_id": ep_id, "brain_variant": "default"},
        )
    )
    # Distinct brain_variant for same episode_id is allowed.
    await repo.upsert_memory(
        Memory(
            tenant_id="t-idx",
            agent_id="a-idx",
            project_id="p-idx",
            scope="agent",
            type="episodic",
            content_raw="Episode indexed lookup test",
            summary="Variant B",
            embedding_model="none/interim-reflect",
            provenance={"episode_id": ep_id, "brain_variant": "variant-b"},
        )
    )
    # Duplicate live (tenant_id, agent_id, episode_id, brain_variant) raises UniqueViolation.
    with pytest.raises(psycopg.errors.UniqueViolation):
        await repo.upsert_memory(
            Memory(
                tenant_id="t-idx",
                agent_id="a-idx",
                project_id="p-idx",
                scope="agent",
                type="episodic",
                content_raw="dup",
                summary="dup",
                embedding_model="none/interim-reflect",
                provenance={"episode_id": ep_id, "brain_variant": "default"},
            )
        )

    async with repo._conn(tenant_id="t-idx") as conn:
        await conn.execute("SET LOCAL enable_seqscan = off")
        plan_rows = await (
            await conn.execute(
                """
                EXPLAIN (FORMAT TEXT)
                SELECT id FROM memories
                WHERE tenant_id = 't-idx'
                  AND agent_id = 'a-idx'
                  AND (provenance->>'episode_id') = %s
                  AND provenance ? 'episode_id'
                """,
                (ep_id,),
            )
        ).fetchall()
        plan_text = "\n".join(str(next(iter(r.values()))) for r in plan_rows)
        assert "idx_memories_tenant_agent_episode_id" in plan_text


async def test_reflect_types_search_filter_and_composite_ranking(repo: Repository) -> None:
    """reflect() stores types; search filters types; ranking prioritizes trust/durability."""
    surface = AccessSurface(repo)
    ctx = ActorContext(
        agent_id="a-rank",
        project_id="p-rank",
        tenant_id="t-rank",
        scopes=frozenset({"agent", "project"}),
    )
    e1 = await surface.memory_add(
        ctx, content="PG18 schema migration notes deployment", type_hint="semantic"
    )
    e2 = await surface.memory_add(
        ctx, content="Deploy checklist deployment steps", type_hint="procedural"
    )
    e3 = await surface.memory_add(ctx, content="Incident happened on Monday deployment")

    llm = MagicMock()
    llm.chat = AsyncMock(
        return_value=(
            "```json\n"
            f'[{{"episode_id": "{e1}", "summary": "PG18 schema deployment", '
            f'"type": "semantic"}},'
            f'{{"episode_id": "{e2}", "summary": "Deployment preflight", "type": "procedural"}},'
            f'{{"episode_id": "{e3}", "summary": "Monday log note", "type": "episodic"}}]'
            "\n```"
        )
    )
    created = await reflect(repo, tenant_id="t-rank", agent_id="a-rank", llm=llm)
    assert created == 3

    sem_hits = await surface.memory_search(ctx, "deployment", memory_types=["semantic"])
    assert len(sem_hits) == 1
    assert sem_hits[0].memory_type == "semantic"
    assert sem_hits[0].score > 0.0 and sem_hits[0].relevance_score == pytest.approx(
        sem_hits[0].score
    )

    # Type-differentiated decay + trust/confidence ranking test with identical query text:
    old_ts = datetime.now(UTC) - timedelta(days=90)
    low_ep = await repo.upsert_memory(
        Memory(
            tenant_id="t-rank-cmp",
            agent_id="a-cmp",
            project_id="p-cmp",
            scope="agent",
            type="episodic",
            content_raw="tokencache invariant benchmark",
            summary="tokencache invariant benchmark",
            embedding_model="text-embedding-3-small",
            provenance={"source": "test"},
            confidence=0.5,
            source_trust="agent",
        ),
        embedding=_vec(0.1),
    )
    high_sem = await repo.upsert_memory(
        Memory(
            tenant_id="t-rank-cmp",
            agent_id="a-cmp",
            project_id="p-cmp",
            scope="agent",
            type="semantic",
            content_raw="tokencache invariant benchmark",
            summary="tokencache invariant benchmark",
            embedding_model="text-embedding-3-small",
            provenance={"source": "test"},
            confidence=0.95,
            source_trust="human",
        ),
        embedding=_vec(0.1),
    )
    async with repo._conn(tenant_id="t-rank-cmp") as conn:
        await conn.execute(
            "UPDATE memories SET valid_from = %s WHERE tenant_id = 't-rank-cmp' AND id = ANY(%s)",
            (old_ts, [low_ep, high_sem]),
        )
    scored = await repo.get_memories_scored(
        tenant_id="t-rank-cmp",
        agent_id="a-cmp",
        project_id="p-cmp",
        query="tokencache",
        query_vec=_vec(0.1),
        k=5,
    )
    assert len(scored) == 2
    assert scored[0][0].id == high_sem
    assert scored[0][1] > scored[1][1]


async def test_consolidate_partition_lineage_and_supersede_atomic(repo: Repository) -> None:
    """consolidate_memories isolates type/variant; memory_supersede works atomically."""
    surface = AccessSurface(repo)
    ctx = ActorContext(
        agent_id="a-cons",
        project_id="p-cons",
        tenant_id="t-cons",
        scopes=frozenset({"agent", "project"}),
    )

    m_sem = await repo.upsert_memory(
        Memory(
            tenant_id="t-cons",
            agent_id="a-cons",
            project_id="p-cons",
            scope="agent",
            type="semantic",
            content_raw="shared rule text",
            summary="shared rule text",
            embedding_model="none/interim-reflect",
            confidence=0.9,
            provenance={"brain_variant": "default"},
        )
    )
    m_proc = await repo.upsert_memory(
        Memory(
            tenant_id="t-cons",
            agent_id="a-cons",
            project_id="p-cons",
            scope="agent",
            type="procedural",
            content_raw="shared rule text",
            summary="shared rule text",
            embedding_model="none/interim-reflect",
            confidence=0.7,
            provenance={"brain_variant": "default"},
        )
    )
    m_var_b = await repo.upsert_memory(
        Memory(
            tenant_id="t-cons",
            agent_id="a-cons",
            project_id="p-cons",
            scope="agent",
            type="semantic",
            content_raw="shared rule text",
            summary="shared rule text",
            embedding_model="none/interim-reflect",
            confidence=0.8,
            provenance={"brain_variant": "variant-b"},
        )
    )
    m_sem_dup = await repo.upsert_memory(
        Memory(
            tenant_id="t-cons",
            agent_id="a-cons",
            project_id="p-cons",
            scope="agent",
            type="semantic",
            content_raw="shared rule text",
            summary="shared rule text",
            embedding_model="none/interim-reflect",
            confidence=0.5,
            provenance={"brain_variant": "default"},
        )
    )

    cons = await repo.consolidate_memories(tenant_id="t-cons", agent_id="a-cons", scope="agent")
    assert cons["merged"] == 1

    # Distinct type (m_proc) & variant (m_var_b) stay active; loser has supersedes=None.
    got_sem = await repo.get_memory(m_sem, tenant_id="t-cons")
    got_proc = await repo.get_memory(m_proc, tenant_id="t-cons")
    got_var_b = await repo.get_memory(m_var_b, tenant_id="t-cons")
    assert got_sem is not None and got_sem.valid_to is None
    assert got_proc is not None and got_proc.valid_to is None
    assert got_var_b is not None and got_var_b.valid_to is None
    loser = await repo.get_memory(m_sem_dup, tenant_id="t-cons")
    assert loser is not None and loser.status == "superseded" and loser.supersedes is None
    assert loser.provenance["superseded_by_winner"] == m_sem

    # Atomic memory_supersede replaces m_sem -> new_id cleanly.
    sup = await surface.memory_supersede(
        ctx,
        old_memory_id=m_sem,
        summary="updated semantic rule text",
        reason="refinement",
        type="semantic",
        confidence=0.98,
    )
    old_after = await repo.get_memory(m_sem, tenant_id="t-cons")
    new_after = await repo.get_memory(sup["new_memory_id"], tenant_id="t-cons")
    assert old_after is not None and old_after.status == "superseded"
    assert old_after.provenance["superseded_by"] == sup["new_memory_id"]
    assert new_after is not None and new_after.supersedes == m_sem and new_after.valid_to is None

    # memory_forget rejects cross-tenant or nonexistent superseded_by target.
    foreign_id = await repo.upsert_memory(
        Memory(
            tenant_id="t-other-cons",
            agent_id="a-cons",
            scope="agent",
            type="semantic",
            content_raw="foreign",
            summary="foreign",
            embedding_model="none/interim-reflect",
            provenance={"source": "test"},
        )
    )
    with pytest.raises(ValidationError):
        await surface.memory_forget(ctx, m_proc, reason="bad link", superseded_by=foreign_id)

    # Cross-agent supersede defenses + episode_id/brain_variant preservation:
    # 1. Agent-B cannot supersede Agent-A's private agent-scoped memory via MemoryCore.supersede
    from engramory.core.memory import MemoryCore

    core = MemoryCore(repo=repo, default_tenant_id="t-cons")
    priv_a = await repo.upsert_memory(
        Memory(
            tenant_id="t-cons",
            agent_id="agent-a",
            project_id="p-cons",
            scope="agent",
            type="semantic",
            content_raw="agent-a private",
            summary="agent-a private",
            embedding_model="none/interim-reflect",
            provenance={"episode_id": "ep-sup-1", "brain_variant": "default"},
        )
    )
    with pytest.raises(PermissionError):
        await core.supersede(
            old_memory_id=priv_a,
            new_memory=Memory(
                agent_id="agent-b",
                tenant_id="t-cons",
                scope="agent",
                type="semantic",
                content_raw="hijack",
                summary="hijack",
                embedding_model="none/interim-reflect",
                provenance={"episode_id": "ep-sup-1", "brain_variant": "default"},
            ),
            reason="unauthorized",
            agent_id="agent-b",
        )
    # Agent-A CAN supersede preserving episode_id + brain_variant without UniqueViolation
    sup_a = await core.supersede(
        old_memory_id=priv_a,
        new_memory=Memory(
            agent_id="agent-a",
            tenant_id="t-cons",
            project_id="p-cons",
            scope="agent",
            type="semantic",
            content_raw="agent-a v2",
            summary="agent-a v2",
            embedding_model="none/interim-reflect",
            provenance={"episode_id": "ep-sup-1", "brain_variant": "default"},
        ),
        reason="refresh",
        agent_id="agent-a",
    )
    assert sup_a != priv_a

    # 2. Agent-B superseding shared project memory by Agent-A into scope='agent'
    #    must write replacement under agent-B's namespace (never agent-A's) & audit project scope.
    proj_a = await repo.upsert_memory(
        Memory(
            tenant_id="t-cons",
            agent_id="agent-a",
            project_id="p-cons",
            scope="project",
            type="semantic",
            content_raw="shared project fact",
            summary="shared project fact",
            embedding_model="none/interim-reflect",
            provenance={"source": "test"},
        )
    )
    ctx_b = ActorContext(
        agent_id="agent-b",
        project_id="p-cons",
        tenant_id="t-cons",
        scopes=frozenset({"agent", "project"}),
    )
    sup_b = await surface.memory_supersede(
        ctx_b,
        old_memory_id=proj_a,
        summary="agent-b local override",
        reason="local personalization",
        scope="agent",
    )
    new_b = await repo.get_memory(sup_b["new_memory_id"], tenant_id="t-cons")
    assert new_b is not None and new_b.agent_id == "agent-b" and new_b.scope == "agent"
