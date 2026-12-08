"""Unit tests for PLAN-027 Phase 3 (CHG-016 / pc-task-1453):
L2 GraphRAG wiring, multi-worker leases & NATS wake, memory_distill, and telemetry batcher.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from engramory.access.authz import KNOWN_ACTIONS, ActorContext
from engramory.access.surface import AccessSurface, AuthzError
from engramory.adapters.dev.graph_neo4j import (
    Neo4jGraphAdapter,
    _cypher_node_scope_clause,
    _scope_cypher_params,
)
from engramory.core.memory_cache import (
    acquire_reflect_lease,
    check_distill_cooldown,
    release_reflect_lease,
)
from engramory.core.models import AgentProfile, Episode, GraphEntity, GraphRelation, Memory
from engramory.core.repository import Repository, _graph_node_visibility_where
from engramory.core.telemetry_batcher import RetrievalTelemetryBatcher, uuidv7
from engramory.mcp.server import McpServer
from engramory.workers.distillation import reflect
from engramory.workers.graph_projection import project_batch
from engramory.workers.runner import run_worker_loop

_CTX = ActorContext(
    agent_id="agent-alpha",
    project_id="proj-1",
    tenant_id="tenant-1",
    domain_id="dom-1",
    scopes=frozenset({"agent", "project", "domain"}),
)


def _make_ep(
    ep_id: str,
    *,
    scope: str = "project",
    agent_id: str = "agent-alpha",
    tenant_id: str = "tenant-1",
    project_id: str | None = "proj-1",
    domain_id: str | None = "dom-1",
    origin: dict[str, str] | None = None,
) -> Episode:
    meta: dict[str, object] = {"scope": scope}
    if origin is not None:
        meta["origin"] = origin
    return Episode(
        id=ep_id,
        agent_id=agent_id,
        project_id=project_id,
        domain_id=domain_id,
        tenant_id=tenant_id,
        content_raw=f"Learned lesson for {ep_id}",
        kind="lesson",
        metadata=meta,
    )


class _MemCache:
    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}

    async def get(self, *, key: str) -> bytes | None:
        return self.store.get(key)

    async def set(self, *, key: str, value: bytes, ttl_seconds: int = 60) -> None:
        self.store[key] = value

    async def delete(self, *, key: str) -> None:
        self.store.pop(key, None)

    async def mget(self, *, keys: list[str]) -> list[bytes | None]:
        return [self.store.get(k) for k in keys]

    async def incr(self, *, key: str) -> int:
        cur = int(self.store.get(key, b"0").decode() or "0") + 1
        self.store[key] = str(cur).encode()
        return cur

    async def set_nx(self, *, key: str, value: bytes, ttl_seconds: int = 60) -> bool:
        if key in self.store:
            return False
        self.store[key] = value
        return True

    async def expire(self, *, key: str, ttl_seconds: int) -> None:
        return None


@pytest.mark.asyncio
async def test_l2_graphrag_projection_stub_fk_guard_and_scope_gate() -> None:
    repo = MagicMock()
    repo.get_agent_profile = AsyncMock(
        return_value=AgentProfile(agent_id="agent-alpha", tenant_id="tenant-1")
    )
    repo.get_unreflected_episodes = AsyncMock(
        return_value=[
            _make_ep(
                "ep-shared",
                scope="project",
                origin={"chg_id": "CHG-016", "plan_id": "PLAN-027", "doc_id": "SPEC-03"},
            ),
            _make_ep("ep-priv", scope="agent", origin={"chg_id": "CHG-999"}),
        ]
    )
    repo.upsert_memory = AsyncMock(side_effect=["mem-shared", "mem-priv"])
    repo.get_graph_entity = AsyncMock(return_value=None)
    repo.upsert_graph_entity = AsyncMock(return_value=None)
    repo.upsert_graph_relation = AsyncMock(return_value="rel-1")
    repo.acquire_distillation_lease = AsyncMock(return_value=True)
    repo.release_distillation_lease = AsyncMock(return_value=None)

    llm = MagicMock()
    llm.chat = AsyncMock(
        return_value=json.dumps(
            [
                {"episode_id": "ep-shared", "summary": "Shared GraphRAG fact", "type": "semantic"},
                {"episode_id": "ep-priv", "summary": "Private agent secret", "type": "episodic"},
            ]
        )
    )
    llm.embed = AsyncMock(return_value=[[0.1] * 1536, [0.2] * 1536])

    graph = MagicMock()
    graph.upsert_node = AsyncMock(return_value=None)
    graph.upsert_edge = AsyncMock(return_value=None)

    created = await reflect(
        repo,
        tenant_id="tenant-1",
        agent_id="agent-alpha",
        llm=llm,
        graph=graph,
    )
    assert created == 2

    # Shared scope projected MEMORY + 4 stub anchors (CHG-016, PLAN-027, SPEC-03, project:proj-1)
    # Private scope="agent" episode MUST NOT project to GraphEntity/GraphRelation
    entity_calls = [c.args[0] for c in repo.upsert_graph_entity.call_args_list]
    entity_ids = [e.id for e in entity_calls]
    assert "mem-shared" in entity_ids
    assert "mem-priv" not in entity_ids
    assert "CHG-016" in entity_ids
    assert "PLAN-027" in entity_ids
    assert "SPEC-03" in entity_ids
    assert "project:proj-1" in entity_ids

    chg_stub = next(e for e in entity_calls if e.id == "CHG-016")
    assert chg_stub.properties.get("stub") is True
    assert chg_stub.properties.get("project_id") == "proj-1"

    mem_ent = next(e for e in entity_calls if e.id == "mem-shared")
    assert mem_ent.entity_type == "MEMORY"
    assert mem_ent.properties["scope"] == "project"
    assert mem_ent.properties["memory_type"] == "semantic"

    rel_calls = [c.args[0] for c in repo.upsert_graph_relation.call_args_list]
    assert any(
        r.src_id == "mem-shared" and r.dst_id == "CHG-016" and r.rel_type == "DERIVED_FROM"
        for r in rel_calls
    )
    assert any(
        r.src_id == "mem-shared" and r.dst_id == "PLAN-027" and r.rel_type == "REFERENCES"
        for r in rel_calls
    )
    assert all(r.src_id != "mem-priv" for r in rel_calls)

    # Incremental GraphPort batch projection ran directly (not full reproject_all)
    assert graph.upsert_node.await_count == len(entity_calls)
    assert graph.upsert_edge.await_count == len(rel_calls)


@pytest.mark.asyncio
async def test_graph_scope_purge_and_sdd_exclusions() -> None:
    pg_vis = _graph_node_visibility_where("e")
    assert "COALESCE(e.properties->>'scope', '') <> 'agent'" in pg_vis
    assert "e.properties->>'agent_id' = %(agent_id)s" in pg_vis

    cy_vis = _cypher_node_scope_clause("n")
    assert "coalesce(n.scope, '') <> 'agent'" in cy_vis
    assert "n.agent_id = $agent_id" in cy_vis
    assert (
        _scope_cypher_params(
            tenant_id="t1",
            project_id="p1",
            domain_id=None,
            allowed_scopes=["project"],
            agent_id="a1",
        )["agent_id"]
        == "a1"
    )

    # Repository.purge_stale_graph_entities excludes 'MEMORY'
    captured_queries: list[str] = []
    mock_cur = MagicMock()
    mock_cur.fetchall = AsyncMock(return_value=[])
    mock_conn = MagicMock()

    async def _fake_exec(sql: str, params: Mapping[str, Any] | None = None) -> MagicMock:
        _ = params
        captured_queries.append(sql)
        return mock_cur

    mock_conn.execute = _fake_exec
    mock_conn.transaction = MagicMock(
        return_value=MagicMock(
            __aenter__=AsyncMock(return_value=None),
            __aexit__=AsyncMock(return_value=False),
        )
    )
    repo = Repository("postgresql://user:pass@127.0.0.1:5432/db")
    repo._conn = MagicMock(
        return_value=MagicMock(
            __aenter__=AsyncMock(return_value=mock_conn), __aexit__=AsyncMock(return_value=False)
        )
    )
    await repo.purge_stale_graph_entities(tenant_id="t1", project_id="p1", active_ids=["SPEC-1"])
    assert any("MEMORY" in q and "CONCEPT" in q for q in captured_queries)

    # Neo4j purge_stale_nodes keeps KB exclusion AND excludes :MEMORY
    mock_session = AsyncMock()
    mock_driver = MagicMock()
    mock_driver.session.return_value.__aenter__.return_value = mock_session
    neo = Neo4jGraphAdapter(driver=mock_driver)
    await neo.purge_stale_nodes(tenant_id="t1", active_ids=["SPEC-1"], exclude_kb_labels=True)
    cypher = mock_session.run.await_args[0][0]
    assert "NOT (n:DOCUMENT OR n:SECTION OR n:MEDIA_BLOB OR n:CONCEPT)" in cypher
    assert "NOT n:MEMORY" in cypher

    # AccessSurface context_slice/blast_radius exclude MEMORY nodes & search expands provenance
    surf_repo = MagicMock()
    surf_repo.record_audit = AsyncMock(return_value=None)
    surf_repo.find_neighbors = AsyncMock(return_value=[])
    surf_repo.get_memories = AsyncMock(
        return_value=[
            Memory(
                id="mem-1",
                agent_id="agent-alpha",
                project_id="proj-1",
                domain_id="dom-1",
                tenant_id="tenant-1",
                scope="project",
                type="semantic",
                content_raw="raw",
                summary="sum",
                embedding_model="embed",
                provenance={"origin": {"chg_id": "CHG-016"}},
            )
        ]
    )
    surf_repo.log_retrievals = AsyncMock(return_value=["ret-1"])
    surf_repo.find_ancestors = AsyncMock(
        return_value=[
            {"id": "SPEC-01", "labels": ["SPEC"], "properties": {}},
            {"id": "mem-1", "labels": ["MEMORY"], "properties": {}},
        ]
    )
    surf_repo.find_descendants = AsyncMock(
        return_value=[
            {"id": "IPLAN-16", "labels": ["IPLAN"], "properties": {}},
            {"id": "mem-1", "labels": ["MEMORY"], "properties": {}},
        ]
    )

    surf_graph = MagicMock()
    surf_graph.neighbors = AsyncMock(
        side_effect=[
            [{"id": "CHG-016"}],
            [{"id": "PLAN-027"}],
        ]
    )
    surf_graph.ancestors = AsyncMock(return_value=[])
    surf_graph.descendants = AsyncMock(return_value=[])

    surface = AccessSurface(surf_repo, graph=surf_graph)
    hits = await surface.memory_search(
        _CTX, "sum", scope="project", expand_graph=True, include_recent_l1=False
    )
    assert hits[0].provenance["related_entities"] == ["CHG-016", "PLAN-027"]

    slice_nodes = await surface.context_slice(_CTX, task_id="IPLAN-16")
    assert [n["id"] for n in slice_nodes] == ["SPEC-01"]
    blast_nodes = await surface.blast_radius(_CTX, doc_id="SPEC-01")
    assert [n["id"] for n in blast_nodes] == ["IPLAN-16"]

    # graph_neighbors forwards agent_id=_CTX.agent_id for scope="agent" ownership checks
    surf_graph.neighbors = AsyncMock(return_value=[{"id": "edge-agent"}])
    gn_hits = await surface.graph_neighbors(_CTX, id="mem-priv-1", scope="agent")
    assert [n["id"] for n in gn_hits] == ["edge-agent"]
    assert surf_graph.neighbors.call_args.kwargs["agent_id"] == _CTX.agent_id


@pytest.mark.asyncio
async def test_multi_worker_leases_valkey_and_db_fallback() -> None:
    cache = _MemCache()
    assert (
        await acquire_reflect_lease(
            cache, tenant_id="t1", agent_id="a1", owner_id="w1", ttl_seconds=60
        )
        is True
    )
    assert (
        await acquire_reflect_lease(
            cache, tenant_id="t1", agent_id="a1", owner_id="w2", ttl_seconds=60
        )
        is False
    )
    # Same owner can renew cleanly
    assert (
        await acquire_reflect_lease(
            cache, tenant_id="t1", agent_id="a1", owner_id="w1", ttl_seconds=60
        )
        is True
    )
    await release_reflect_lease(cache, tenant_id="t1", agent_id="a1", owner_id="w1")
    assert (
        await acquire_reflect_lease(
            cache, tenant_id="t1", agent_id="a1", owner_id="w2", ttl_seconds=60
        )
        is True
    )

    # Concurrent reflect() calls with DB fallback lease run LLM synthesis only once
    lock = asyncio.Lock()
    db_holder: dict[tuple[str, str], str] = {}
    reflected = False

    async def _db_acq(
        *, tenant_id: str, agent_id: str, owner_id: str, ttl_seconds: int = 120
    ) -> bool:
        async with lock:
            k = (tenant_id, agent_id)
            if k in db_holder:
                return False
            db_holder[k] = owner_id
            return True

    async def _db_rel(*, tenant_id: str, agent_id: str, owner_id: str) -> None:
        async with lock:
            k = (tenant_id, agent_id)
            if db_holder.get(k) == owner_id:
                db_holder.pop(k, None)

    async def _get_unreflected(**kwargs: Any) -> list[Episode]:
        _ = kwargs
        nonlocal reflected
        if reflected:
            return []
        return [_make_ep("ep-1", scope="agent")]

    async def _slow_chat(**kwargs: Any) -> str:
        _ = kwargs
        nonlocal reflected
        await asyncio.sleep(0.05)
        reflected = True
        return json.dumps([{"episode_id": "ep-1", "summary": "Once", "type": "procedural"}])

    repo = MagicMock()
    repo.get_agent_profile = AsyncMock(return_value=AgentProfile(agent_id="a1", tenant_id="t1"))
    repo.get_unreflected_episodes = AsyncMock(side_effect=_get_unreflected)
    repo.upsert_memory = AsyncMock(return_value="mem-once")
    repo.acquire_distillation_lease = AsyncMock(side_effect=_db_acq)
    repo.release_distillation_lease = AsyncMock(side_effect=_db_rel)
    llm = MagicMock()
    llm.chat = AsyncMock(side_effect=_slow_chat)

    c1, c2 = await asyncio.gather(
        reflect(repo, tenant_id="t1", agent_id="a1", llm=llm),
        reflect(repo, tenant_id="t1", agent_id="a1", llm=llm),
    )
    assert sorted([c1, c2]) == [0, 1]
    assert llm.chat.await_count == 1


@pytest.mark.asyncio
async def test_worker_wake_listener_triggers_immediate_pass(tmp_path: Path) -> None:
    repo = MagicMock()
    pass_count = 0

    async def _get_targets(*, tenant_id: str | None = None) -> list[str]:
        _ = tenant_id
        nonlocal pass_count
        pass_count += 1
        return []

    repo.get_active_agents_with_unreflected_episodes = AsyncMock(side_effect=_get_targets)

    class _WakeEvents:
        async def publish(self, *, topic: str, event: dict) -> None:
            return None

        async def subscribe(self, *, topic: str):
            if topic == "engramory.reflect.wake.>":
                await asyncio.sleep(0.03)
                yield {"tenant_id": "tenant-1", "agent_id": "agent-alpha"}
                await asyncio.sleep(0.5)
            return

    hb = tmp_path / "worker.hb"
    task = asyncio.create_task(
        run_worker_loop(
            repo,
            events=_WakeEvents(),
            interval_sec=60.0,
            wake_debounce_sec=0.0,
            heartbeat_path=hb,
        )
    )
    await asyncio.sleep(0.2)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    # Initial pass + wake-triggered immediate second pass without waiting 60s
    assert pass_count >= 2


@pytest.mark.asyncio
async def test_memory_distill_mcp_self_scoped_and_rate_limited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "memory_distill" in KNOWN_ACTIONS
    monkeypatch.setenv("ENGRAMORY_DISTILL_COOLDOWN_SEC", "60")
    cache = _MemCache()

    repo = MagicMock()
    repo.record_audit = AsyncMock(return_value=None)
    repo.acquire_distillation_lease = AsyncMock(return_value=True)
    repo.release_distillation_lease = AsyncMock(return_value=None)
    repo.get_agent_profile = AsyncMock(
        return_value=AgentProfile(agent_id="agent-alpha", tenant_id="tenant-1")
    )
    repo.get_unreflected_episodes = AsyncMock(return_value=[_make_ep("ep-d1", scope="agent")])
    repo.upsert_memory = AsyncMock(return_value="mem-d1")
    repo.consolidate_memories = AsyncMock(return_value={"merged": 1, "expired": 0, "run_id": "r1"})

    surface = AccessSurface(repo, cache=cache)
    server = McpServer(surface, _CTX)

    r1 = await server.handle_call_tool("memory_distill", {"consolidate_after": True})
    assert not r1.get("isError")
    d1 = json.loads(r1["content"][0]["text"])
    assert d1["created"] == 1
    assert d1["merged"] == 1
    assert d1["rate_limited"] is False

    # Second call within cooldown is rate-limited
    r2 = await server.handle_call_tool("memory_distill", {})
    d2 = json.loads(r2["content"][0]["text"])
    assert d2["rate_limited"] is True
    assert d2["created"] == 0

    # Unauthorized action check when authz denies (mismatched tenant)
    with pytest.raises(AuthzError):
        await surface.memory_distill(
            ActorContext(
                agent_id="agent-alpha",
                project_id="proj-1",
                tenant_id="other",
                scopes=frozenset(),
            )
        )

    # Check check_distill_cooldown fails open when cache missing
    assert await check_distill_cooldown(None, tenant_id="t1", agent_id="a1") is None


@pytest.mark.asyncio
async def test_async_telemetry_batcher_and_flush_before_feedback() -> None:
    uid = uuidv7()
    assert len(uid) == 36 and uid[14] == "7"

    flushed_batches: list[list[dict]] = []
    repo = MagicMock()
    repo.record_audit = AsyncMock(return_value=None)
    repo.get_memories = AsyncMock(
        return_value=[
            Memory(
                id="11111111-1111-1111-1111-111111111111",
                agent_id="agent-alpha",
                project_id="proj-1",
                domain_id="dom-1",
                tenant_id="tenant-1",
                scope="project",
                type="semantic",
                content_raw="raw",
                summary="telemetry check",
                embedding_model="embed",
                provenance={"episode_id": "ep-telemetry"},
            )
        ]
    )

    recorded_ids: set[str] = set()

    async def _flush_batch(*, tenant_id: str, records: Sequence[Mapping[str, Any]]) -> int:
        _ = tenant_id
        flushed_batches.append(list(records))
        for r in records:
            recorded_ids.add(str(r["id"]))
        return len(records)

    async def _record_feedback(rid: str, outcome: str, **kwargs: Any) -> None:
        _ = outcome, kwargs
        if rid not in recorded_ids:
            raise KeyError(rid)

    repo.flush_retrieval_batch = AsyncMock(side_effect=_flush_batch)
    repo.record_feedback = AsyncMock(side_effect=_record_feedback)

    batcher = RetrievalTelemetryBatcher(repo, batch_size=64, flush_interval_sec=5.0)
    surface = AccessSurface(repo, telemetry_batcher=batcher)

    hits = await surface.memory_search(_CTX, "telemetry", scope="project", include_recent_l1=False)
    assert len(hits) == 1
    assert batcher.pending_count() == 1
    assert len(flushed_batches) == 0

    # Immediate memory_feedback triggers flush_for_retrieval -> no KeyError
    await surface.memory_feedback(_CTX, hits[0].retrieval_id, "useful")
    assert batcher.pending_count() == 0
    assert len(flushed_batches) == 1
    assert flushed_batches[0][0]["id"] == hits[0].retrieval_id
    await surface._close_telemetry()


@pytest.mark.asyncio
async def test_project_batch_projects_entities_and_relations() -> None:
    graph = MagicMock()
    graph.upsert_node = AsyncMock()
    graph.upsert_edge = AsyncMock()
    ents = [
        GraphEntity(
            id="mem-1",
            entity_type="MEMORY",
            name="Mem 1",
            tenant_id="t1",
            properties={"scope": "project"},
        ),
        GraphEntity(
            id="CHG-016",
            entity_type="CHG",
            name="CHG-016",
            tenant_id="t1",
            properties={"stub": True},
        ),
    ]
    rels = [
        GraphRelation(src_id="mem-1", dst_id="CHG-016", rel_type="DERIVED_FROM", tenant_id="t1")
    ]
    nodes, edges = await project_batch(graph, entities=ents, relations=rels)
    assert (nodes, edges) == (2, 1)
    assert graph.upsert_node.await_count == 2
    assert graph.upsert_edge.await_count == 1


@pytest.mark.asyncio
async def test_telemetry_batcher_batch_trigger_and_error_recovery() -> None:
    """Batch threshold overrides armed timer, and flush errors reset _flush_task safely."""
    calls: list[str] = []

    async def _flaky_flush(*, tenant_id: str, records: Sequence[Mapping[str, Any]]) -> int:
        _ = records
        calls.append(tenant_id)
        if tenant_id == "t-fail" and calls.count("t-fail") == 1:
            raise RuntimeError("transient db error")
        return len(records)

    repo = MagicMock()
    repo.flush_retrieval_batch = AsyncMock(side_effect=_flaky_flush)
    batcher = RetrievalTelemetryBatcher(repo, batch_size=3, flush_interval_sec=60.0, max_buffer=3)

    # First enqueue arms timer (< batch_size); reaching batch_size cancels timer and flushes
    ids_fail = batcher.enqueue(
        memory_ids=["m1", "m2"], tenant_id="t-fail", agent_id="a1", project_id=None
    )
    assert batcher._timer_handle is not None
    ids_ok = batcher.enqueue(memory_ids=["m3"], tenant_id="t-ok", agent_id="a1", project_id=None)
    assert batcher._timer_handle is None
    await asyncio.sleep(0.05)

    # t-ok succeeded despite t-fail error; _flush_task was cleared and t-fail retry succeeds
    assert batcher._flush_task is None
    assert "t-ok" in calls
    assert ids_ok[0] not in batcher._pending_by_id
    assert all(rid in batcher._pending_by_id for rid in ids_fail)
    assert await batcher.flush() == 2
    assert batcher.pending_count() == 0

    # Full failing batch (len >= batch_size) defers via timer instead of spin-looping immediately
    batcher_spin = RetrievalTelemetryBatcher(
        repo, batch_size=2, flush_interval_sec=60.0, max_buffer=4
    )
    calls.clear()
    spin_calls = 0

    async def _always_fail(*, tenant_id: str, records: Sequence[Mapping[str, Any]]) -> int:
        _ = tenant_id, records
        nonlocal spin_calls
        spin_calls += 1
        raise RuntimeError("db still down")

    repo.flush_retrieval_batch = AsyncMock(side_effect=_always_fail)
    batcher_spin.enqueue(
        memory_ids=["x1", "x2"], tenant_id="t-spin", agent_id="a1", project_id=None
    )
    await asyncio.sleep(0.05)
    assert spin_calls == 1
    assert batcher_spin._flush_task is None
    assert batcher_spin._timer_handle is not None
    # Prevent aclose() from re-flushing an intentionally down DB
    batcher_spin._queue.clear()
    await batcher_spin.aclose()
    await batcher.aclose()
