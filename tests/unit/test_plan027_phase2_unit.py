"""Unit tests for PLAN-027 Phase 2B ValkeyCacheAdapter, factory, Surface, MCP & CLI."""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock

import pytest

from engramory.access.authz import ActorContext
from engramory.access.surface import AccessSurface
from engramory.adapters.dev.cache_valkey import ValkeyCacheAdapter
from engramory.adapters.factory import dev_adapters
from engramory.cli import _build_parser
from engramory.core.memory import MemoryCore
from engramory.core.models import AgentProfile, Episode, KBSection, Memory, ValidationError
from engramory.core.repository import Repository
from engramory.mcp.server import McpServer

_CTX = ActorContext(
    agent_id="a1",
    project_id="p1",
    tenant_id="t1",
    scopes=frozenset({"agent", "project", "domain"}),
    domain_id="core",
)


@pytest.mark.asyncio
async def test_valkey_adapter_failopen_and_redacts_credentials(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with pytest.raises(ValueError, match="requires ENGRAMORY_CACHE_URL"):
        ValkeyCacheAdapter("")
    with pytest.raises(ValueError, match="redis://"):
        ValkeyCacheAdapter("http://127.0.0.1:6379/0")

    sample_tok = "unit-cache-check-123"
    bad_url = "redis://" + f"enguser:{sample_tok}@127.0.0.1:1/0"
    adapter = ValkeyCacheAdapter(bad_url, socket_connect_timeout=0.05, socket_timeout=0.05)
    with caplog.at_level(logging.WARNING):
        assert await adapter.get(key="k") is None
        await adapter.set(key="k", value=b"v", ttl_seconds=10)
        await adapter.delete(key="k")
        assert await adapter.mget(keys=["k1", "k2"]) == [None, None]
        assert await adapter.mget(keys=[]) == []
        assert await adapter.incr(key="ctr") == 0
        assert await adapter.set_nx(key="nx", value=b"1", ttl_seconds=5) is False
        await adapter.lpush_capped(key="l1", value=b"x", max_len=5, ttl_seconds=60)
        assert await adapter.lrange(key="l1") == []
        await adapter.expire(key="k", ttl_seconds=10)
        await adapter.expire(key="k", ttl_seconds=0)
        await adapter.sadd(key="s", members=["m1"], ttl_seconds=10)
        assert await adapter.smembers(key="s") == []
        assert await adapter.delete_many(keys=["k"]) == 0
        assert await adapter.delete_many(keys=[]) == 0
        assert await adapter.ping() is False
    assert sample_tok not in caplog.text
    await adapter.aclose()


def test_valkey_adapter_sequential_loops_and_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ENGRAMORY_CACHE_URL", raising=False)
    no_cache = dev_adapters("postgresql://u:p@127.0.0.1:5432/db")
    assert no_cache.cache is None
    with_cache = dev_adapters(
        "postgresql://u:p@127.0.0.1:5432/db", cache_url="redis://127.0.0.1:1/0"
    )
    assert isinstance(with_cache.cache, ValkeyCacheAdapter)

    adapter = ValkeyCacheAdapter("redis://127.0.0.1:1/0", socket_connect_timeout=0.02)
    assert asyncio.run(adapter.ping()) is False
    assert asyncio.run(adapter.ping()) is False
    asyncio.run(adapter.close())


@pytest.mark.asyncio
async def test_surface_ep_ret_rejection_and_memory_types_suppress_l1() -> None:
    ep = Episode(
        id="ep-9",
        agent_id="a1",
        project_id="p1",
        domain_id="core",
        tenant_id="t1",
        kind="note",
        content_raw="Recent unreflected L1 note",
        metadata={"scope": "agent"},
    )
    repo = AsyncMock()
    repo.record_audit = AsyncMock()
    repo.get_memories = AsyncMock(return_value=[])
    repo.log_retrievals = AsyncMock(return_value=[])
    repo.get_recent_unreflected_episodes = AsyncMock(return_value=[ep])

    surface = AccessSurface(repo)
    with pytest.raises(ValidationError, match="L1 episode hit"):
        await surface.memory_feedback(_CTX, "ep-ret:ep-9", "useful")

    repo_real = Repository("postgresql://u:p@127.0.0.1:1/db", min_size=0, open_timeout=0.05)
    with pytest.raises(ValidationError, match="L1 episode hit"):
        await repo_real.record_feedback("ep-ret:ep-9", "useful", tenant_id="t1")

    sem_only = await surface.memory_search(_CTX, "Recent", memory_types=["semantic"])
    assert sem_only == []
    assert repo.get_recent_unreflected_episodes.await_count == 0

    with_l1 = await surface.memory_search(_CTX, "Recent", memory_types=["episodic"])
    assert len(with_l1) == 1 and with_l1[0].retrieval_id == "ep-ret:ep-9"
    assert with_l1[0].memory_type == "episodic"

    recent = await surface.memory_recent_episodes(_CTX, scope="agent", limit=5)
    assert len(recent) == 1 and recent[0]["episode_id"] == "ep-9"

    srv = McpServer(surface, _CTX)
    mcp_res = await srv.handle_call_tool("memory_recent_episodes", {"scope": "agent", "limit": 5})
    assert "ep-9" in mcp_res["content"][0]["text"]


@pytest.mark.asyncio
async def test_cold_cache_k1_window_matches_older_unreflected_episode() -> None:
    newer_non_match = Episode(
        id="ep-new-other",
        agent_id="a1",
        project_id="p1",
        domain_id="core",
        tenant_id="t1",
        kind="note",
        content_raw="Unrelated telemetry heartbeat",
        metadata={"scope": "agent"},
    )
    older_match = Episode(
        id="ep-old-match",
        agent_id="a1",
        project_id="p1",
        domain_id="core",
        tenant_id="t1",
        kind="note",
        content_raw="Postgres advisory lock deadlock troubleshooting guide",
        metadata={"scope": "agent"},
    )
    seen_limits: list[int] = []

    async def _fake_recent(**kwargs: object) -> list[Episode]:
        lim = int(kwargs.get("limit", 0))  # type: ignore[arg-type]  # reason: kwargs dict[str, object] from AsyncMock
        seen_limits.append(lim)
        return [newer_non_match, older_match]

    repo = AsyncMock()
    repo.record_audit = AsyncMock()
    repo.get_memories = AsyncMock(return_value=[])
    repo.log_retrievals = AsyncMock(return_value=[])
    repo.get_recent_unreflected_episodes = AsyncMock(side_effect=_fake_recent)

    surface = AccessSurface(repo)
    hits = await surface.memory_search(_CTX, "advisory lock deadlock", k=1)
    assert seen_limits == [50]
    assert len(hits) == 1 and hits[0].retrieval_id == "ep-ret:ep-old-match"


@pytest.mark.asyncio
async def test_memory_core_and_cli_parser_phase2() -> None:
    class _MemCache:
        def __init__(self) -> None:
            self.kv: dict[str, bytes] = {}
            self.lists: dict[str, list[bytes]] = {}
            self.sets: dict[str, set[str]] = {}

        async def get(self, *, key: str) -> bytes | None:
            return self.kv.get(key)

        async def set(self, *, key: str, value: bytes, ttl_seconds: int | None = None) -> None:
            del ttl_seconds
            self.kv[key] = value

        async def incr(self, *, key: str) -> int:
            val = int(self.kv.get(key, b"0").decode("ascii")) + 1
            self.kv[key] = str(val).encode("ascii")
            return val

        async def set_nx(self, *, key: str, value: bytes, ttl_seconds: int | None = None) -> bool:
            del ttl_seconds
            if key in self.kv:
                return False
            self.kv[key] = value
            return True

        async def lpush_capped(
            self, *, key: str, value: bytes, max_len: int, ttl_seconds: int
        ) -> None:
            del ttl_seconds
            items = self.lists.setdefault(key, [])
            items.insert(0, value)
            del items[max_len:]

        async def expire(self, *, key: str, ttl_seconds: int) -> None:
            del key, ttl_seconds

        async def sadd(
            self, *, key: str, members: list[str] | tuple[str, ...], ttl_seconds: int | None = None
        ) -> None:
            del ttl_seconds
            self.sets.setdefault(key, set()).update(members)

    repo = AsyncMock()
    repo.add_episode = AsyncMock(return_value="ep-c1")
    repo.get_memories = AsyncMock(
        return_value=[
            Memory(
                id="m1",
                content_raw="raw",
                summary="sum",
                type="semantic",
                embedding_model="embed",
                provenance={"episodes": ["e1"]},
                agent_id="a1",
                tenant_id="t1",
            )
        ]
    )
    repo.get_agent_profile = AsyncMock(
        return_value=AgentProfile(agent_id="a1", tenant_id="t1", display_name="A1")
    )
    repo.consolidate_memories = AsyncMock(return_value={"merged": 1, "expired": 0, "run_id": "r1"})
    repo.search_kb_sections = AsyncMock(
        return_value=[KBSection(id="kb1", doc_id="D1", citation="c1", text="t", tenant_id="t1")]
    )

    llm = AsyncMock()
    llm.embed_model = "embed"
    llm.embed = AsyncMock(return_value=[[0.1] * 1536])
    mem_cache = _MemCache()
    core = MemoryCore(repo, llm=llm, cache=mem_cache)  # type: ignore[arg-type]  # reason: minimal async cache double
    assert await core.add_episode(agent_id="a1", content="hello", tenant_id="t1") == "ep-c1"
    assert any(k.startswith("eng:l1:") for k in mem_cache.lists)
    epoch_before = [v for k, v in mem_cache.kv.items() if k.startswith("eng:epoch:")][0]

    rows1 = await core.search(query="sum", agent_id="a1", tenant_id="t1")
    rows2 = await core.search(query="sum", agent_id="a1", tenant_id="t1")
    assert len(rows1) == 1 and len(rows2) == 1
    assert llm.embed.await_count == 1
    assert (await core.consolidate(agent_id="a1", tenant_id="t1"))["merged"] == 1
    epoch_after = [v for k, v in mem_cache.kv.items() if k.startswith("eng:epoch:")][0]
    assert int(epoch_after.decode("ascii")) == int(epoch_before.decode("ascii")) + 1

    parser = _build_parser()
    ns_recent = parser.parse_args(["memory", "recent", "--session-id", "s1", "--limit", "10"])
    assert ns_recent.session_id == "s1" and ns_recent.limit == 10
    ns_add = parser.parse_args(["memory", "add", "--content", "x", "--session-id", "s2"])
    assert ns_add.session_id == "s2"
    ns_search = parser.parse_args(["memory", "search", "--query", "q", "--no-recent-l1"])
    assert ns_search.no_recent_l1 is True
