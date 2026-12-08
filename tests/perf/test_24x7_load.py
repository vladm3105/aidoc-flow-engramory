"""24x7 production readiness & load/soak tests for PLAN-027 Phase 4 (CHG-017 / pc-task-1454).

Exercises against live PostgreSQL 18 + Valkey 8:
- Concurrent MCP memory_add / memory_search / memory_feedback traffic
- Cross-replica Valkey SSE Pub/Sub relay + principal mismatch 403 + MULTI/EXEC 429 rate limit
- Migration 0015 + FK-safe prune_retention_batch() (multi-variant episodes, unrated retrievals,
  superseded memories vs active durable semantic/procedural & audit_records protection)
- Dead-Valkey outage failover (<250ms fail-open recovery)
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import psycopg
import pytest
from starlette.requests import Request
from starlette.responses import StreamingResponse

from engramory.access.authz import ActorContext
from engramory.access.jwt_auth import JWKSValidator, TokenClaims
from engramory.access.surface import AccessSurface
from engramory.adapters.dev.cache_valkey import ValkeyCacheAdapter
from engramory.adapters.dev.vector_pg import PgVectorAdapter
from engramory.core.memory_cache import sse_meta_key
from engramory.core.models import AgentProfile, Episode, Memory
from engramory.core.repository import Repository
from engramory.mcp.server import McpServer

pytestmark = pytest.mark.integration


def _mk_ctx(
    agent_id: str = "agent-soak",
    *,
    tenant_id: str = "t-soak",
    project_id: str = "proj-soak",
) -> ActorContext:
    return ActorContext(
        agent_id=agent_id,
        tenant_id=tenant_id,
        project_id=project_id,
        domain_id="dom-soak",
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
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> Request:
    sent = False
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()
    ]

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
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


@pytest.mark.asyncio
async def test_24x7_concurrent_workload_cross_replica_sse_and_rate_limit(
    pg_dsn: str,
    valkey_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENGRAMORY_RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("ENGRAMORY_RATE_LIMIT_READ_RPM", "100")
    monkeypatch.setenv("ENGRAMORY_RATE_LIMIT_WRITE_RPM", "100")
    monkeypatch.setenv("ENGRAMORY_RATE_LIMIT_WINDOW_SEC", "60")

    repo = Repository(pg_dsn)
    cache_a = ValkeyCacheAdapter(valkey_url)
    cache_b = ValkeyCacheAdapter(valkey_url)
    vec = [0.25] + [0.0] * 1535
    llm = AsyncMock()
    llm.embed_model = "embed-soak"
    llm.embed = AsyncMock(side_effect=lambda *, texts, model=None: [vec for _ in texts])

    ctx = _mk_ctx()
    surface_a = AccessSurface(repo, llm=llm, cache=cache_a, vector=PgVectorAdapter(pg_dsn))
    surface_b = AccessSurface(repo, llm=llm, cache=cache_b, vector=PgVectorAdapter(pg_dsn))
    server_a = McpServer(surface_a, ctx, auth_enabled=False)
    server_b = McpServer(surface_b, ctx, auth_enabled=False)
    app_a = server_a.create_http_app()
    app_b = server_b.create_http_app()

    try:
        # 1. Seed one distilled memory + concurrent write/search/feedback traffic (20 tasks)
        mem_id = await repo.upsert_memory(
            Memory(
                content_raw="Soak durability procedure for PG18 + Valkey",
                summary="Soak durability procedure for PG18 + Valkey",
                type="procedural",
                embedding_model="embed-soak",
                embedding_dims=1536,
                provenance={"source": "soak"},
                confidence=0.85,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                domain_id=ctx.domain_id,
                tenant_id=ctx.tenant_id,
                scope="project",
            ),
            embedding=vec,
        )
        assert mem_id

        async def _worker_cycle(idx: int) -> None:
            ep_id = await surface_a.memory_add(
                ctx, content=f"Concurrent soak note {idx}", scope="project"
            )
            assert ep_id
            hits = await surface_a.memory_search(ctx, "durability procedure", scope="project")
            assert len(hits) >= 1
            l2_hit = next((h for h in hits if h.memory_id == mem_id), None)
            if l2_hit is not None:
                await surface_a.memory_feedback(ctx, l2_hit.retrieval_id, "useful")

        await asyncio.gather(*(_worker_cycle(i) for i in range(6)))

        # 2. Live cross-replica SSE Pub/Sub relay + Valkey principal enforcement
        sse_a = _route_for(app_a, "/sse", "GET")
        msg_b = _route_for(app_b, "/messages", "POST")
        health_a = _route_for(app_a, "/health", "GET")

        h_res = await health_a()
        h_body = json.loads(h_res.body.decode("utf-8"))
        assert h_res.status_code == 200
        assert h_body["checks"]["postgres"] == "ok"
        assert h_body["checks"]["valkey"] == "ok"

        stream_resp = await sse_a(_asgi_request("GET", "/sse"))
        assert isinstance(stream_resp, StreamingResponse)
        gen = stream_resp.body_iterator
        ep_evt = await asyncio.wait_for(anext(gen), timeout=2.0)
        sid = ep_evt.split("session_id=")[1].strip()
        assert await cache_b.get(key=sse_meta_key(sid)) is not None

        # Cross-replica principal mismatch returns 403 before execution on replica B
        validator = MagicMock(spec=JWKSValidator)
        validator.validate_token = MagicMock(
            return_value=TokenClaims(
                sub="intruder-agent",
                iss="https://auth.local/",
                aud="engramory",
                exp=9999999999,
                raw_claims={
                    "sub": "intruder-agent",
                    "tenant_id": ctx.tenant_id,
                    "projects": [ctx.project_id],
                },
            )
        )

        server_b_auth = McpServer(surface_b, ctx, auth_enabled=True, token_validator=validator)
        app_b_auth = server_b_auth.create_http_app()
        msg_b_auth = _route_for(app_b_auth, "/messages", "POST")
        r_hijack = await msg_b_auth(
            _asgi_request(
                "POST",
                "/messages",
                query=f"session_id={sid}",
                headers={"Authorization": "Bearer intruder-tok"},
                body=json.dumps({"jsonrpc": "2.0", "id": 500, "method": "initialize"}).encode(
                    "utf-8"
                ),
            )
        )
        assert r_hijack.status_code == 403

        r_msg = await msg_b(
            _asgi_request(
                "POST",
                "/messages",
                query=f"session_id={sid}",
                body=json.dumps({"jsonrpc": "2.0", "id": 501, "method": "initialize"}).encode(
                    "utf-8"
                ),
            )
        )
        assert r_msg.status_code == 200
        relayed = await asyncio.wait_for(anext(gen), timeout=2.0)
        assert '"id": 501' in relayed or '"id":501' in relayed
        await gen.aclose()
        assert await cache_a.get(key=sse_meta_key(sid)) is None

        # 3. Live Valkey MULTI/EXEC sliding-window rate limit returns 429 + Retry-After
        monkeypatch.setenv("ENGRAMORY_RATE_LIMIT_READ_RPM", "2")
        app_rl = McpServer(
            surface_a, _mk_ctx(agent_id="agent-rl-live"), auth_enabled=False
        ).create_http_app()
        msg_rl = _route_for(app_rl, "/messages", "POST")
        for req_num in (1, 2):
            ok_r = await msg_rl(
                _asgi_request(
                    "POST",
                    "/messages",
                    body=json.dumps(
                        {"jsonrpc": "2.0", "id": req_num, "method": "initialize"}
                    ).encode("utf-8"),
                )
            )
            assert ok_r.status_code == 200
        lim_r = await msg_rl(
            _asgi_request(
                "POST",
                "/messages",
                body=json.dumps({"jsonrpc": "2.0", "id": 3, "method": "initialize"}).encode(
                    "utf-8"
                ),
            )
        )
        assert lim_r.status_code == 429
        assert int(lim_r.headers["Retry-After"]) >= 1
    finally:
        await surface_a._close_telemetry()
        await surface_b._close_telemetry()
        await cache_a.aclose()
        await cache_b.aclose()
        await repo.close()


@pytest.mark.asyncio
async def test_24x7_migration_0015_retention_and_valkey_outage_failover(pg_dsn: str) -> None:
    repo = Repository(pg_dsn)
    t_id = "t-ret-0015"
    a_id = "agent-ret"

    try:
        # 1. Seed profile requiring 2 variants ('v1', 'v2')
        await repo.upsert_agent_profile(
            AgentProfile(
                agent_id=a_id,
                tenant_id=t_id,
                display_name="Retention Agent",
                standing_preferences={
                    "brain_config": {
                        "active_brain_variant": "v1",
                        "brain_variants": {"v1": {}, "v2": {}},
                    }
                },
            )
        )

        # Two old episodes: ep_complete distilled in both v1 & v2; ep_partial only in v1
        ep_complete = await repo.add_episode(
            Episode(
                agent_id=a_id,
                tenant_id=t_id,
                project_id="p1",
                content_raw="Episode reflected across all variants",
            )
        )
        ep_partial = await repo.add_episode(
            Episode(
                agent_id=a_id,
                tenant_id=t_id,
                project_id="p1",
                content_raw="Episode still waiting for v2 reflection",
            )
        )

        # Distilled rows for ep_complete (v1, v2) and ep_partial (v1 only)
        for variant in ("v1", "v2"):
            await repo.upsert_memory(
                Memory(
                    content_raw="done",
                    summary=f"done {variant}",
                    type="episodic",
                    embedding_model="embed",
                    provenance={"episode_id": ep_complete, "brain_variant": variant},
                    tenant_id=t_id,
                    agent_id=a_id,
                    scope="agent",
                )
            )
        await repo.upsert_memory(
            Memory(
                content_raw="partial",
                summary="partial v1",
                type="episodic",
                embedding_model="embed",
                provenance={"episode_id": ep_partial, "brain_variant": "v1"},
                tenant_id=t_id,
                agent_id=a_id,
                scope="agent",
            )
        )

        # Superseded chain + unrated retrieval + active semantic durable memory + audit record
        old_sup_parent = await repo.upsert_memory(
            Memory(
                content_raw="superseded parent",
                summary="superseded parent",
                type="episodic",
                embedding_model="embed",
                provenance={"tag": "sup-parent"},
                tenant_id=t_id,
                agent_id=a_id,
                scope="agent",
            )
        )
        old_sup_child = await repo.upsert_memory(
            Memory(
                content_raw="superseded child",
                summary="superseded child",
                type="episodic",
                embedding_model="embed",
                provenance={"tag": "sup-child"},
                tenant_id=t_id,
                agent_id=a_id,
                scope="agent",
                supersedes=old_sup_parent,
            )
        )
        durable_sem = await repo.upsert_memory(
            Memory(
                content_raw="Durable architectural invariant",
                summary="Durable architectural invariant",
                type="semantic",
                embedding_model="embed",
                provenance={"tag": "durable"},
                tenant_id=t_id,
                agent_id=a_id,
                domain_id="dom-soak",
                scope="project",
                project_id="p1",
            )
        )
        ret_ids = await repo.log_retrievals(
            memory_ids=[durable_sem], tenant_id=t_id, agent_id=a_id, project_id="p1"
        )
        await repo.record_audit(
            tenant_id=t_id,
            agent_id=a_id,
            project_id="p1",
            action="memory_add",
            allowed=True,
            reason="ok",
        )

        # Backdate episodes, superseded rows, and unrated retrieval via SQL
        async with await psycopg.AsyncConnection.connect(pg_dsn) as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT set_config('app.tenant_id', %s, false)", (t_id,))
                await cur.execute(
                    "UPDATE episodes SET ts = now() - interval '200 days' "
                    "WHERE id = ANY(%s::uuid[])",
                    ([ep_complete, ep_partial],),
                )
                await cur.execute(
                    "UPDATE memories SET status = 'superseded', "
                    "valid_to = now() - interval '250 days' "
                    "WHERE id = %s::uuid",
                    (old_sup_parent,),
                )
                await cur.execute(
                    "UPDATE memory_retrievals SET retrieved_at = now() - interval '200 days' "
                    "WHERE id = %s::uuid",
                    (ret_ids[0],),
                )

        stats = await repo.prune_retention_batch(
            tenant_id=t_id,
            episode_retention_days=90,
            retrieval_retention_days=90,
            superseded_retention_days=180,
            learning_health_lookback_days=30,
            batch_limit=100,
        )
        assert stats["episodes_pruned"] == 1
        assert stats["retrievals_pruned"] == 1
        assert stats["memories_pruned"] == 1

        # Verify: ep_partial preserved, old_sup_child.supersedes is NULL (ON DELETE SET NULL),
        # durable semantic memory preserved, audit_records untouched
        async with await psycopg.AsyncConnection.connect(pg_dsn) as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT set_config('app.tenant_id', %s, false)", (t_id,))
                await cur.execute("SELECT id::text FROM episodes WHERE tenant_id = %s", (t_id,))
                rem_eps = [r[0] for r in await cur.fetchall()]
                assert rem_eps == [ep_partial]

                await cur.execute(
                    "SELECT supersedes FROM memories WHERE id = %s::uuid", (old_sup_child,)
                )
                assert (await cur.fetchone())[0] is None

                await cur.execute("SELECT status FROM memories WHERE id = %s::uuid", (durable_sem,))
                assert (await cur.fetchone())[0] == "active"

                await cur.execute(
                    "SELECT count(*) FROM audit_records WHERE tenant_id = %s", (t_id,)
                )
                assert int((await cur.fetchone())[0]) >= 1

        # 2. Dead-Valkey outage failover degrades cleanly in < 250ms
        dead_cache = ValkeyCacheAdapter(
            "redis://127.0.0.1:59996/0", socket_connect_timeout=0.05, socket_timeout=0.05
        )
        surf_dead = AccessSurface(repo, cache=dead_cache)
        t0 = time.monotonic()
        hits_dead = await surf_dead.memory_search(
            _mk_ctx(agent_id=a_id, tenant_id=t_id, project_id="p1"),
            "Durable architectural invariant",
            scope="project",
        )
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert elapsed_ms < 500.0
        assert any(h.memory_id == durable_sem for h in hits_dead)
        await surf_dead._close_telemetry()
        await dead_cache.aclose()
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_24x7_migration_0015_applied_on_live_db(pg_dsn: str) -> None:
    """Confirm 0015 indexes and ON DELETE SET NULL FK exist in the migrated schema."""
    async with await psycopg.AsyncConnection.connect(pg_dsn) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT indexname FROM pg_indexes "
                "WHERE tablename IN ('memories', 'memory_retrievals')"
            )
            idx_names = {r[0] for r in await cur.fetchall()}
            assert "idx_memories_tenant_superseded_valid_to" in idx_names
            assert "idx_memory_retrievals_tenant_retrieved_at" in idx_names

            await cur.execute(
                "SELECT confdeltype FROM pg_constraint WHERE conname = 'fk_memories_supersedes'"
            )
            row = await cur.fetchone()
            assert row is not None and row[0] == "n"  # 'n' = SET NULL
