"""Memory core — orchestrates retrieval, write, and distillation via MemoryPort."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import fields
from typing import Any

from engramory.core.memory_cache import (
    EMBED_TTL_SECONDS,
    EMBEDDING_DIMS,
    bump_epoch,
    emb_key,
    pack_embedding_f32,
    push_l1_episode,
    unpack_embedding_f32,
)
from engramory.core.models import Episode, Memory, ValidationError, thaw_value
from engramory.core.poisoning_guard import inspect_memory_write
from engramory.core.repository import Repository
from engramory.ports import CachePort, LLMPort, VectorPort


def _thaw_value(value: Any) -> Any:
    """Convert frozen MappingProxyType / tuples / nested collections into plain structures."""
    return thaw_value(value)


def _dataclass_to_dict(obj: Any) -> dict[str, Any]:
    """Serialize a frozen model dataclass without failing on MappingProxyType fields."""
    return {f.name: _thaw_value(getattr(obj, f.name)) for f in fields(obj)}


class MemoryCore:
    """Hexagonal L0 MemoryPort orchestration over PostgreSQL Repository + optional LLM/Vector."""

    def __init__(
        self,
        repo: Repository,
        *,
        llm: LLMPort | None = None,
        vector: VectorPort | None = None,
        cache: CachePort | None = None,
        default_tenant_id: str = "default",
    ) -> None:
        self._repo = repo
        self._llm = llm
        self._vector = vector
        self._cache = cache
        self._default_tenant_id = default_tenant_id

    async def _embed_query_cached(self, query: str) -> Sequence[float] | None:
        if self._llm is None or not query.strip():
            return None
        model_name = str(
            getattr(self._llm, "embed_model", None)
            or getattr(self._llm, "_default_embed_model", None)
            or "embed"
        )
        ck = emb_key(model_name, EMBEDDING_DIMS, query)
        if self._cache is not None:
            cached = unpack_embedding_f32(await self._cache.get(key=ck))
            if cached is not None:
                return cached
        try:
            vecs = await self._llm.embed(texts=[query])
            if vecs and len(vecs[0]) == EMBEDDING_DIMS:
                packed = pack_embedding_f32(vecs[0])
                if self._cache is not None and packed is not None:
                    await self._cache.set(key=ck, value=packed, ttl_seconds=EMBED_TTL_SECONDS)
                return vecs[0]
        except Exception:  # noqa: S110, BLE001  # reason: lexical search remains functional when embedder is unavailable
            return None
        return None

    async def add_episode(
        self,
        *,
        agent_id: str,
        content: str,
        project_id: str | None = None,
        domain_id: str | None = None,
        tenant_id: str | None = None,
        kind: str = "note",
        metadata: Mapping[str, Any] | None = None,
    ) -> str:
        """Append a screened L1 Episode and return its UUID."""
        tid = (tenant_id or self._default_tenant_id).strip()
        clean_content = inspect_memory_write(
            content,
            tenant_id=tid,
            writer_agent_id=agent_id,
            target="episode",
        )
        ep = Episode(
            agent_id=agent_id,
            content_raw=clean_content,
            project_id=project_id,
            domain_id=domain_id,
            tenant_id=tid,
            kind=kind,
            metadata=dict(metadata or {}),
        )
        ep_id = await self._repo.add_episode(ep)
        await push_l1_episode(self._cache, episode_id=ep_id, episode=ep)
        await bump_epoch(self._cache, tid)
        return ep_id

    async def search(
        self,
        *,
        query: str,
        agent_id: str | None = None,
        project_id: str | None = None,
        domain_id: str | None = None,
        tenant_id: str | None = None,
        scope: str = "agent",
        memory_types: Sequence[str] | None = None,
        k: int = 8,
        include_advisory: bool = False,
        token_budget: int | None = None,
    ) -> Sequence[Mapping[str, Any]]:
        """Retrieve ranked memories visible within the requested scope ladder."""
        tid = (tenant_id or self._default_tenant_id).strip()
        allowed_scopes: tuple[str, ...]
        if scope == "agent":
            allowed_scopes = ("agent",)
        elif scope == "project":
            allowed_scopes = ("agent", "project")
        elif scope == "domain":
            allowed_scopes = ("agent", "project", "domain")
        elif scope == "space":
            allowed_scopes = ("agent", "project", "domain", "space")
        else:
            raise ValidationError(f"Unsupported memory search scope: {scope!r}")

        query_vec: Sequence[float] | None = None
        if self._llm is not None and query.strip():
            try:
                vecs = await self._llm.embed(texts=[query])
                if vecs:
                    query_vec = vecs[0]
            except Exception:  # noqa: S110, BLE001  # reason: lexical search remains functional when embedder is unavailable
                query_vec = None

        repo_kwargs: dict[str, Any] = {
            "tenant_id": tid,
            "agent_id": agent_id,
            "project_id": project_id,
            "domain_id": domain_id,
            "k": k,
            "query": query,
            "query_vec": query_vec,
            "scopes": allowed_scopes,
        }
        if memory_types is not None:
            repo_kwargs["memory_types"] = memory_types
        rows = await self._repo.get_memories(**repo_kwargs)
        out: list[dict[str, Any]] = []
        used_tokens = 0
        for mem in rows:
            if not include_advisory and mem.status != "active":
                continue
            text = mem.summary or mem.content_raw
            toks = max(1, len(text.split()))
            if token_budget is not None and (used_tokens + toks) > token_budget:
                continue
            used_tokens += toks
            rec = _dataclass_to_dict(mem)
            rec["memory_id"] = mem.id
            rec["retrieval_id"] = None
            out.append(rec)
        return out

    async def reflect(
        self,
        *,
        agent_id: str,
        project_id: str | None = None,
        tenant_id: str | None = None,
    ) -> int:
        """Distill unreflected episodes for `agent_id` into L2 memories."""
        del project_id
        from engramory.workers.distillation import reflect as run_reflect

        tid = (tenant_id or self._default_tenant_id).strip()
        return await run_reflect(
            self._repo,
            tenant_id=tid,
            agent_id=agent_id,
            llm=self._llm,
            vector=self._vector,
            cache=self._cache,
        )

    async def consolidate(
        self,
        *,
        agent_id: str,
        tenant_id: str | None = None,
        project_id: str | None = None,
        domain_id: str | None = None,
        scope: str = "agent",
    ) -> Mapping[str, Any]:
        """Consolidate duplicate and stale memories for `agent_id`."""
        tid = (tenant_id or self._default_tenant_id).strip()
        res = await self._repo.consolidate_memories(
            tenant_id=tid,
            agent_id=agent_id,
            project_id=project_id,
            domain_id=domain_id,
            scope=scope,
        )
        await bump_epoch(self._cache, tid)
        return res

    async def feedback(
        self,
        *,
        retrieval_id: str,
        outcome: str,
        tenant_id: str | None = None,
        agent_id: str | None = None,
    ) -> None:
        """Record retrieval quality outcome for an existing retrieval."""
        tid = (tenant_id or self._default_tenant_id).strip()
        await self._repo.record_feedback(
            retrieval_id,
            outcome,
            tenant_id=tid,
            caller_agent_id=agent_id,
        )
        await bump_epoch(self._cache, tid)

    async def forget(
        self,
        *,
        memory_id: str,
        reason: str,
        superseded_by: str | None = None,
        tenant_id: str | None = None,
        agent_id: str | None = None,
    ) -> None:
        """Soft-retire a memory preserving provenance."""
        tid = (tenant_id or self._default_tenant_id).strip()
        retire_kwargs: dict[str, Any] = {
            "tenant_id": tid,
            "caller_agent_id": agent_id,
        }
        if superseded_by is not None:
            retire_kwargs["superseded_by"] = superseded_by
        if reason:
            retire_kwargs["reason"] = reason
        await self._repo.retire_memory(
            memory_id,
            **retire_kwargs,
        )
        await bump_epoch(self._cache, tid)
        if reason:
            await self._repo.record_audit(
                tenant_id=tid,
                agent_id=agent_id or "memory-core",
                project_id=None,
                action="memory_forget",
                allowed=True,
                reason=f"{memory_id}: {reason}",
            )

    async def supersede(
        self,
        *,
        old_memory_id: str,
        new_memory: Memory,
        reason: str | None = None,
        embedding: Sequence[float] | None = None,
        tenant_id: str | None = None,
        agent_id: str | None = None,
    ) -> str:
        """Atomically supersede ``old_memory_id`` with ``new_memory``."""
        tid = (tenant_id or self._default_tenant_id).strip()
        new_id = await self._repo.supersede_memory(
            old_memory_id,
            new_memory,
            tenant_id=tid,
            embedding=embedding,
            reason=reason,
            caller_agent_id=agent_id,
        )
        await bump_epoch(self._cache, tid)
        return new_id

    async def get_profile(
        self,
        *,
        agent_id: str,
        tenant_id: str | None = None,
    ) -> Mapping[str, Any]:
        """Return the agent's standing identity profile."""
        tid = (tenant_id or self._default_tenant_id).strip()
        profile = await self._repo.get_agent_profile(agent_id, tenant_id=tid)
        if profile is None:
            return {"agent_id": agent_id, "tenant_id": tid, "standing_preferences": {}}
        return _dataclass_to_dict(profile)
