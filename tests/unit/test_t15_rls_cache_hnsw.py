"""Unit and integration checks for T1.5 (pc-task-2380):
- Non-superuser DB roles (engramory_app / engramory_worker) & compose/env defaults
- ENGRAMORY_CACHE_URL wiring in compose.platform.yaml & docker-compose.yml
- MCP token_budget clamping + provenance/graph_context token accounting
- get_memories_scored HNSW candidate CTE when query_vec is provided
- Optional --extra extraction (docling) staying out of default runtime
- Negative cross-tenant RLS integration tests (when live pg_dsn is available)
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from engramory.access.authz import ActorContext
from engramory.access.surface import (
    MAX_TOKEN_BUDGET,
    AccessSurface,
    _clamp_token_budget,
    _hit_token_count,
)
from engramory.core.models import Memory
from engramory.core.repository import Repository
from engramory.mcp.server import McpServer

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_compose_and_env_wire_cache_and_non_superuser_roles() -> None:
    platform_yaml = (REPO_ROOT / "compose.platform.yaml").read_text(encoding="utf-8")
    assert platform_yaml.count("ENGRAMORY_CACHE_URL=${ENGRAMORY_CACHE_URL:-}") == 2
    assert "ENGRAMORY_APP_DATABASE_URL:-${ENGRAMORY_DATABASE_URL:?OpenBao secret required}" in (
        platform_yaml
    )
    assert "ENGRAMORY_WORKER_DATABASE_URL:-${ENGRAMORY_DATABASE_URL:?OpenBao secret required}" in (
        platform_yaml
    )

    dev_yaml = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "./db/init:/docker-entrypoint-initdb.d:ro" in dev_yaml
    assert "engramory_app" in dev_yaml
    assert "engramory_worker" in dev_yaml
    assert dev_yaml.count("ENGRAMORY_CACHE_URL: ${ENGRAMORY_CACHE_URL:-redis://valkey:6379/0}") == 2

    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "ENGRAMORY_CACHE_URL=" in env_example
    assert "ENGRAMORY_APP_DB_USER=engramory_app" in env_example
    assert "ENGRAMORY_WORKER_DB_USER=engramory_worker" in env_example

    init_sql = (REPO_ROOT / "db" / "init" / "001_non_superuser_roles.sql").read_text(
        encoding="utf-8"
    )
    assert "NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS" in init_sql
    assert "engramory_app" in init_sql
    assert "engramory_worker" in init_sql
    sql_body = "\n".join(
        line for line in init_sql.splitlines() if not line.lstrip().startswith("--")
    )
    assert "PASSWORD '" not in sql_body.upper()


def test_docling_extraction_extra_remains_optional() -> None:
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert 'extraction = ["docling>=2.0"' in pyproject
    assert "--extra extraction" not in dockerfile
    assert "docling" not in dockerfile.lower()


def test_clamp_token_budget_and_hit_token_count() -> None:
    assert _clamp_token_budget(None) is None
    assert _clamp_token_budget(0) == 1
    assert _clamp_token_budget(-50) == 1
    assert _clamp_token_budget(500) == 500
    assert _clamp_token_budget(MAX_TOKEN_BUDGET + 99999) == MAX_TOKEN_BUDGET

    base_tokens = _hit_token_count("short summary", None)
    with_prov = _hit_token_count(
        "short summary",
        {"source": "l2", "related_entities": [f"ent-{i}" for i in range(40)]},
    )
    assert with_prov > base_tokens


@pytest.mark.asyncio
async def test_mcp_token_budget_schema_and_clamping() -> None:
    ctx = ActorContext(
        agent_id="a1",
        project_id="p1",
        tenant_id="t1",
        scopes=frozenset({"agent", "project"}),
    )
    surface = MagicMock(spec=AccessSurface)
    surface._decide = AsyncMock()
    surface.memory_search = AsyncMock(return_value=[])
    surface.docs_slice_runbook = AsyncMock(
        return_value={"l0_steps": [], "l2_memories": [], "token_budget": MAX_TOKEN_BUDGET}
    )
    server = McpServer(surface=surface, ctx=ctx)

    list_resp = await server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tools_by_name = {t["name"]: t for t in list_resp["result"]["tools"]}
    for tool_name in ("memory_search", "docs_slice_runbook"):
        schema = tools_by_name[tool_name]["inputSchema"]["properties"]["token_budget"]
        assert schema["minimum"] == 1
        assert schema["maximum"] == MAX_TOKEN_BUDGET

    await server.handle_call_tool(
        "memory_search",
        {"query": "hello", "token_budget": 10_000_000},
        ctx=ctx,
    )
    assert surface.memory_search.await_args.kwargs["token_budget"] == MAX_TOKEN_BUDGET

    await server.handle_call_tool(
        "memory_search",
        {"query": "hello", "token_budget": -5},
        ctx=ctx,
    )
    assert surface.memory_search.await_args.kwargs["token_budget"] == 1

    await server.handle_call_tool(
        "docs_slice_runbook",
        {"doc_id": "rb-1", "token_budget": 999_999},
        ctx=ctx,
    )
    assert surface.docs_slice_runbook.await_args.kwargs["token_budget"] == MAX_TOKEN_BUDGET


@pytest.mark.asyncio
async def test_memory_search_counts_provenance_and_graph_context_tokens() -> None:
    mem = Memory(
        id="mem-1",
        agent_id="a1",
        project_id="p1",
        tenant_id="t1",
        scope="agent",
        type="semantic",
        content_raw="tiny",
        summary="tiny",
        embedding_model="embed",
        provenance={"episode_ids": ["ep-1"]},
    )
    repo = MagicMock(spec=Repository)
    repo.get_memories_scored = AsyncMock(return_value=[(mem, 0.95)])
    repo.log_retrievals = AsyncMock(return_value=["ret-1"])
    graph = MagicMock()
    graph.neighbors = AsyncMock(
        return_value=[{"id": f"entity-{i:04d}-" + "z" * 20} for i in range(25)]
    )

    surface = AccessSurface(repo, graph=graph)
    ctx = ActorContext(
        agent_id="a1",
        project_id="p1",
        tenant_id="t1",
        scopes=frozenset({"agent"}),
    )

    # With expand_graph=True and tight budget, provenance+related_entities exceed 40 tokens.
    tight_hits = await surface.memory_search(
        ctx, query="tiny", token_budget=40, expand_graph=True, include_recent_l1=False
    )
    assert tight_hits == []

    # With ample budget, the hit is returned and token_count accounts for provenance payload.
    wide_hits = await surface.memory_search(
        ctx, query="tiny", token_budget=2000, expand_graph=True, include_recent_l1=False
    )
    assert len(wide_hits) == 1
    assert wide_hits[0].token_count > len(json.dumps({"related_entities": []})) // 4


@pytest.mark.asyncio
async def test_get_memories_scored_uses_hnsw_candidate_cte_for_vectors() -> None:
    executed: list[tuple[str, dict]] = []

    class _FakeCursor:
        async def fetchall(self):
            return []

    class _FakeConn:
        async def execute(self, sql: str, params: dict):
            executed.append((sql, params))
            return _FakeCursor()

    class _FakeConnCtx:
        async def __aenter__(self):
            return _FakeConn()

        async def __aexit__(self, *_args):
            return False

    repo = Repository("postgresql://unused:unused@127.0.0.1:5432/unused")
    repo._conn = lambda **_kwargs: _FakeConnCtx()  # type: ignore[method-assign]  # reason: fake conn

    # Vector query -> HNSW candidate CTE ordered by cosine distance before rerank
    await repo.get_memories_scored(
        tenant_id="t1",
        agent_id="a1",
        scopes=("agent",),
        k=8,
        query="test",
        query_vec=[0.01] * 1536,
    )
    vec_sql, vec_params = executed[-1]
    assert "WITH vec_candidates AS (" in vec_sql
    assert "ORDER BY embedding <=> %(qv)s::vector ASC" in vec_sql
    assert "UNION ALL" in vec_sql
    assert "LIMIT %(cand_k)s" in vec_sql
    assert vec_params["cand_k"] == 80

    # Lexical-only query -> direct scan without vector CTE
    await repo.get_memories_scored(
        tenant_id="t1",
        agent_id="a1",
        scopes=("agent",),
        k=8,
        query="test",
        query_vec=None,
    )
    lex_sql, _ = executed[-1]
    assert "WITH vec_candidates AS (" not in lex_sql


@pytest.mark.integration
@pytest.mark.asyncio
async def test_non_superuser_roles_cross_tenant_rls_negative(
    pg_dsn: str,
    pg_app_dsn: str,
    pg_worker_dsn: str,
) -> None:
    import psycopg

    tenant_a = f"t-t15-a-{uuid.uuid4().hex[:8]}"
    tenant_b = f"t-t15-b-{uuid.uuid4().hex[:8]}"

    # Assert role attributes are strictly non-superuser and NOBYPASSRLS
    async with await psycopg.AsyncConnection.connect(pg_dsn) as adm:
        rows = await (
            await adm.execute(
                "SELECT rolname, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = ANY(%s)",
                (["engramory_app", "engramory_worker"],),
            )
        ).fetchall()
        role_map = {r[0]: (bool(r[1]), bool(r[2])) for r in rows}
        assert role_map["engramory_app"] == (False, False)
        assert role_map["engramory_worker"] == (False, False)

    repo_a = Repository(pg_app_dsn)
    mem_a = await repo_a.upsert_memory(
        Memory(
            agent_id="agent-a",
            project_id="proj-a",
            tenant_id=tenant_a,
            scope="agent",
            content_raw="alpha confidential token",
            summary="alpha confidential token",
            type="semantic",
            embedding_model="test-embed",
            embedding_dims=1536,
            provenance={"episode_ids": ["ep-a"]},
        )
    )
    assert mem_a

    # Negative & positive RLS controls directly over pg_app_dsn (independent of SQL WHERE tenant_id)
    async with await psycopg.AsyncConnection.connect(pg_app_dsn) as app_conn:
        # Unset app.tenant_id -> 0 rows visible
        unset_cnt = await (
            await app_conn.execute(
                "SELECT COUNT(*) FROM memories WHERE tenant_id = %s", (tenant_a,)
            )
        ).fetchone()
        assert unset_cnt is not None and unset_cnt[0] == 0

        # app.tenant_id = tenant_b -> 0 rows from tenant_a visible
        await app_conn.execute("SELECT set_config('app.tenant_id', %s, false)", (tenant_b,))
        cross_cnt = await (
            await app_conn.execute(
                "SELECT COUNT(*) FROM memories WHERE tenant_id = %s", (tenant_a,)
            )
        ).fetchone()
        assert cross_cnt is not None and cross_cnt[0] == 0

        # Positive control: app.tenant_id = tenant_a -> exactly 1 row visible
        await app_conn.execute("SELECT set_config('app.tenant_id', %s, false)", (tenant_a,))
        own_cnt = await (
            await app_conn.execute(
                "SELECT COUNT(*) FROM memories WHERE tenant_id = %s", (tenant_a,)
            )
        ).fetchone()
        assert own_cnt is not None and own_cnt[0] == 1

    # Negative: engramory_worker WITHOUT app.worker_sweep='on' cannot see tenant_a rows
    async with await psycopg.AsyncConnection.connect(pg_worker_dsn) as w_conn:
        await w_conn.execute("SELECT set_config('app.tenant_id', %s, false)", (tenant_b,))
        cnt = await (
            await w_conn.execute("SELECT COUNT(*) FROM memories WHERE tenant_id = %s", (tenant_a,))
        ).fetchone()
        assert cnt is not None and cnt[0] == 0


@pytest.mark.integration
@pytest.mark.asyncio
async def test_get_memories_scored_hnsw_cte_merges_embedded_and_unembedded(
    pg_app_dsn: str,
) -> None:
    tenant_id = f"t-hnsw-{uuid.uuid4().hex[:8]}"
    repo = Repository(pg_app_dsn)
    qv = [0.01] * 1536

    emb_id = await repo.upsert_memory(
        Memory(
            agent_id="agent-h",
            project_id="proj-h",
            tenant_id=tenant_id,
            scope="agent",
            content_raw="hybrid vector candidate alpha",
            summary="hybrid vector candidate alpha",
            type="semantic",
            embedding_model="test-embed",
            embedding_dims=1536,
            provenance={"episode_ids": ["ep-emb"]},
        ),
        embedding=qv,
    )
    lex_id = await repo.upsert_memory(
        Memory(
            agent_id="agent-h",
            project_id="proj-h",
            tenant_id=tenant_id,
            scope="agent",
            content_raw="hybrid lexical fallback alpha",
            summary="hybrid lexical fallback alpha",
            type="semantic",
            embedding_model="test-embed",
            embedding_dims=1536,
            provenance={"episode_ids": ["ep-lex"]},
        ),
        embedding=None,
    )

    scored = await repo.get_memories_scored(
        tenant_id=tenant_id,
        agent_id="agent-h",
        scopes=("agent",),
        k=10,
        query="hybrid alpha",
        query_vec=qv,
    )
    ids = [m.id for m, _ in scored]
    assert emb_id in ids
    assert lex_id in ids
    # Embedded exact-match row should rank strictly above unembedded lexical fallback.
    score_by_id = {m.id: s for m, s in scored}
    assert score_by_id[emb_id] > score_by_id[lex_id]
