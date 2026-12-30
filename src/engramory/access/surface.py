"""AccessSurface — the tool layer every agent call goes through (SPEC-01).

Order of operations on every call: authorize (default deny) -> audit the
decision -> execute. Fail-closed (ADR-06/EARS.01.03.c900): StoreUnavailable
propagates as a retryable error; a denial NEVER degrades into data exposure —
if even the audit write fails, the caller gets an error, not results.

TRUST MODEL (the assumption the whole wall rests on): ActorContext is an
AUTHENTICATED principal. The MCP gateway constructs it exclusively from
verified OIDC claims (Keycloak dev / Identity Platform / Entra ID); nothing
client-supplied may reach ActorContext.tenant_id or .scopes. This module
never re-verifies identity — it authorizes what the gateway already
authenticated.

Retrieval note (interim, until the LLMPort dev adapter lands): memory_search
ranks by recency — the query text scopes the *audit trail*, not the ranking.
SPEC-03 rank fusion (vector + lexical + recency) arrives with the retrieval
service; the surface contract (MemoryHit with retrieval_id + token_count)
is already final. Reads are bound to the caller's own project (ctx.project_id);
domain-level targeting arrives with BRD-04 when ActorContext gains domain
membership.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import inspect
import json
import logging
import math
import os
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from engramory.access.authz import (
    PERSONA_ROLES,
    VALID_APPROVER_TYPES,
    ActorContext,
    AuthzDecision,
    TargetScope,
    authorize,
)
from engramory.core.memory_cache import (
    DISTILL_COOLDOWN_SECONDS,
    EMBED_TTL_SECONDS,
    EMBEDDING_DIMS,
    PROFILE_TTL_SECONDS,
    SEARCH_TTL_SECONDS,
    bump_epoch,
    check_distill_cooldown,
    deserialize_kb_sections,
    deserialize_kept_rows,
    deserialize_profile,
    emb_key,
    episode_to_l1_record,
    filter_l1_records,
    get_or_init_epoch,
    l0_kb_key,
    l2_search_key,
    pack_embedding_f32,
    profile_key,
    publish_reflect_wake,
    purge_agent_l1,
    push_l1_episode,
    read_l1_episodes,
    serialize_kb_sections,
    serialize_kept_rows,
    serialize_profile,
    unpack_embedding_f32,
)
from engramory.core.models import (
    MEMORY_TYPES,
    AgentProfile,
    Episode,
    KBDocument,
    KBRunbookStep,
    KBSection,
    Memory,
    ValidationError,
    thaw_mapping,
    thaw_value,
)
from engramory.core.otel import get_telemetry
from engramory.core.poisoning_guard import (
    MemoryPoisoningError,
    inspect_memory_write,
    sanitize_portable_text,
    sanitize_portable_value,
)
from engramory.core.repository import Repository, StoreUnavailable, normalize_memory_types
from engramory.core.telemetry_batcher import RetrievalTelemetryBatcher
from engramory.ports import CachePort, EventsPort, GraphPort, LLMPort, StoragePort

logger = logging.getLogger(__name__)

# PRD.01.perf.context_token_budget — the default and hard upper cap on injected context.
DEFAULT_TOKEN_BUDGET = 2000
MAX_TOKEN_BUDGET = 16000
# Surface-level bounds (availability): callers cannot turn one tool call into
# an unbounded amount of store work.
MAX_K = 100
MAX_CONTENT_BYTES = 65536
MAX_METADATA_BYTES = 65536
MAX_SURFACE_BLOB_BYTES = 16 * 1024 * 1024
_RESERVED_EPISODE_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "scope",
        "effectiveness_score",
        "producer",
        "origin",
        "agent_type",
        "agent_role",
        "persona_instance_id",
        "calibration_delta",
        "_verified_space_scope",
    }
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_APPROVED_JUDGE_VERDICTS = frozenset({"approve", "approved", "pass", "passed"})
_PAPERCLIP_VERDICT_KEYS = frozenset(
    {
        "task_id",
        "commit_sha",
        "verdict",
        "confidence",
        "judge_model",
        "rubric_hash",
        "rationale",
    }
)

# Ladder order (ADR-07): a request at level L may see L and every narrower
# level the caller holds — never a level the caller was not granted.
_LADDER = ("agent", "project", "domain", "space")

_CANONICAL_VIRTUAL_PROJECTS: frozenset[str] = frozenset(
    {"platform-core", "aiops", "b-local", "security"}
)
_DEFAULT_GITEA_OWNER_PREFIX = "vladm3105/"

# Pure-Python static map mirroring aiops-harness/registry/projects.yaml (v3.0.0)
# plus explicit short/legacy-namespace aliases (paperclip, beelocal).
# Zero runtime dependency on aiops-harness.
LEGACY_PROJECT_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        # platform-core
        "agents-skills-config": "platform-core",
        "aidoc-context-tools": "platform-core",
        "aidoc-flow-engramory": "platform-core",
        "aidoc-framework": "platform-core",
        "aidoc-hybrid-ci": "platform-core",
        "aidoc-observability-monitoring": "platform-core",
        "litellm-laya": "platform-core",
        "paperclip": "platform-core",
        "platform-activepieces": "platform-core",
        "platform-backup-dr": "platform-core",
        "platform-chatwoot": "platform-core",
        "platform-dagger": "platform-core",
        "platform-data": "platform-core",
        "platform-data-contracts": "platform-core",
        "platform-databases": "platform-core",
        "platform-docs": "platform-core",
        "platform-edge-gateway": "platform-core",
        "platform-engramory": "platform-core",
        "platform-holmesgpt": "platform-core",
        "platform-identity": "platform-core",
        "platform-inspect-ai": "platform-core",
        "platform-kaneo": "platform-core",
        "platform-kestra": "platform-core",
        "platform-litellm-laya": "platform-core",
        "platform-nats": "platform-core",
        "platform-observability-monitoring": "platform-core",
        "platform-openbao": "platform-core",
        "platform-paperclip": "platform-core",
        "platform-stage-ops": "platform-core",
        "platform-superset": "platform-core",
        "platform-technology-stack": "platform-core",
        "platform-temporal": "platform-core",
        "platform-updatecli": "platform-core",
        "unified-test-suite": "platform-core",
        # aiops
        "aidoc-flow-interlog": "aiops",
        "aidoc-flow-iplan-standard": "aiops",
        "aidoc-flow-iplanic": "aiops",
        "aidoc-flow-langgraph": "aiops",
        "aidoc-flow-logging": "aiops",
        "aidoc-flow-support-desk": "aiops",
        "aidoc-iplan-runner": "aiops",
        "aiops-agent-dev": "aiops",
        "aiops-agent-pm": "aiops",
        "aiops-agent-support": "aiops",
        "aiops-assistant": "aiops",
        "aiops-developer": "aiops",
        "aiops-edge-runner": "aiops",
        "aiops-flow": "aiops",
        "aiops-harness": "aiops",
        "aiops-pm": "aiops",
        "aiops-saas-stewards": "aiops",
        "aiops-synchora": "aiops",
        "aiops-voice-gateway": "aiops",
        # b-local
        "b-local-agent": "b-local",
        "b-local-core": "b-local",
        "b-local-docs": "b-local",
        "b-local-privy": "b-local",
        "b-local-telegram-ui": "b-local",
        "b_local-website": "b-local",
        "beelocal": "b-local",
        # security
        "platform-security": "security",
    }
)


def normalize_project_alias(project_id: str | None) -> str | None:
    """Soft-normalize known repo/service aliases to canonical Virtual Project slugs.

    Unknown, non-repo, customer, demo, and PLAN-024 virtual-employee identifiers
    are returned verbatim without raising. ``None`` and empty/whitespace strings
    are returned unchanged.
    """
    if project_id is None:
        return None
    stripped = project_id.strip()
    if not stripped:
        return project_id
    lookup = stripped.lower()
    if lookup.startswith(_DEFAULT_GITEA_OWNER_PREFIX):
        lookup = lookup[len(_DEFAULT_GITEA_OWNER_PREFIX) :]
    if lookup in _CANONICAL_VIRTUAL_PROJECTS:
        return lookup
    canonical = LEGACY_PROJECT_ALIASES.get(lookup)
    if canonical is not None:
        return canonical
    return project_id


def _granted_levels(requested: str, granted: frozenset[str]) -> tuple[str, ...]:
    ceiling = _LADDER.index(requested) if requested in _LADDER else 0
    return tuple(level for level in _LADDER[: ceiling + 1] if level in granted)


def _validate_metadata_size(payload: Any, label: str = "metadata") -> None:
    """Bound serialized metadata size to MAX_METADATA_BYTES to prevent store bloat."""
    if not payload:
        return
    encoded = json.dumps(thaw_value(payload), sort_keys=True, default=str).encode("utf-8")
    if len(encoded) > MAX_METADATA_BYTES:
        raise ValidationError(f"{label} exceeds {MAX_METADATA_BYTES} bytes")


class AuthzError(PermissionError):
    """The call was denied; no data was returned. The denial is audited."""


class GovernedWriteRejected(PermissionError):
    """SDD-artifact write without an approved-evidence reference (EARS.01.03.a700)."""


def _token_count(text: str) -> int:
    """Budget heuristic: ~4 chars/token. Replaced by real tokenizer counts when
    the LLMPort adapter lands; the MemoryHit contract does not change."""
    return max(1, len(text) // 4)


def _clamp_token_budget(token_budget: int | None) -> int | None:
    """Clamp non-None caller token budgets into [1, MAX_TOKEN_BUDGET]."""
    if token_budget is None:
        return None
    return max(1, min(int(token_budget), MAX_TOKEN_BUDGET))


def _hit_token_count(summary: str, provenance: Mapping[str, Any] | None = None) -> int:
    """Estimate total tokens for a hit, including provenance and graph_context payload."""
    total = _token_count(summary)
    if provenance:
        prov_json = json.dumps(thaw_mapping(provenance), sort_keys=True, default=str)
        total += _token_count(prov_json)
    return total


_PASSPORT_CANONICAL_KEYS = (
    "schema_version",
    "agent_id",
    "agent_type",
    "display_name",
    "domain_id",
    "specializations",
    "brain_metadata",
    "standing_preferences",
    "skills",
)


def _compute_passport_sha256(payload: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 digest over portable Brain Passport fields."""
    canonical = {k: payload.get(k) for k in _PASSPORT_CANONICAL_KEYS if k in payload}
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _normalize_verdict_sha256(raw: str | None) -> str | None:
    """Normalize and validate a 64-hex SHA-256 judge verdict digest."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValidationError("judge_verdict_sha256 must be a 64-char hex SHA-256 string")
    cleaned = raw.strip().lower()
    if cleaned.startswith("sha256:"):
        cleaned = cleaned[7:].strip()
    if not cleaned:
        return None
    if not _SHA256_HEX_RE.fullmatch(cleaned) or cleaned == ("0" * 64):
        raise GovernedWriteRejected(
            "memory_promote: invalid judge_verdict_sha256 (expected non-zero 64-hex SHA-256)"
        )
    return cleaned


def _compute_judge_verdict_sha256(attestation: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 over a Judge verdict attestation envelope."""
    plain = thaw_mapping(attestation)
    if set(plain.keys()) == _PAPERCLIP_VERDICT_KEYS:
        plain = {
            **plain,
            "confidence": round(float(plain["confidence"]), 6),
        }
    encoded = json.dumps(plain, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def _model_family(model_name: Any) -> str:
    if not isinstance(model_name, str):
        return ""
    cleaned = model_name.strip().lower()
    if not cleaned:
        return ""
    if "/" in cleaned:
        cleaned = cleaned.split("/", 1)[0]
    for fam in ("anthropic", "claude", "openai", "gpt", "google", "gemini", "meta", "llama"):
        if fam in cleaned:
            if fam in ("anthropic", "claude"):
                return "anthropic"
            if fam in ("openai", "gpt"):
                return "openai"
            if fam in ("google", "gemini"):
                return "google"
            if fam in ("meta", "llama"):
                return "meta"
    return cleaned.split("-", 1)[0]


@dataclass(frozen=True, slots=True)
class MemoryHit:
    """SPEC-03 result shape: pass retrieval_id to memory_feedback."""

    memory_id: str
    summary: str
    score: float
    provenance: Mapping[str, Any]
    retrieval_id: str
    token_count: int
    memory_type: str = "episodic"
    relevance_score: float = 0.0
    confidence: float = 0.5


LAYER_ORDER: dict[str, int] = {
    "BRD": 1,
    "PRD": 2,
    "SYS": 3,
    "EARS": 3,
    "SRS": 4,
    "ADR": 5,
    "ARCH": 6,
    "DSG": 7,
    "SPEC": 8,
    "BDD": 8,
    "TDD": 9,
    "IPLAN": 10,
    "CHG": 11,
    "EVAL": 12,
}


def _extract_layer_prefix(node: Mapping[str, Any]) -> str:
    nid = str(node.get("id", "")).split(":", 1)[-1]
    if "-" in nid:
        return nid.split("-")[0].upper()
    labels = node.get("labels", [])
    for lbl in labels:
        lbl_upper = str(lbl).upper()
        if lbl_upper in LAYER_ORDER:
            return lbl_upper
    return "UNKNOWN"


def _accepts_kwarg(fn: Any, kwarg: str) -> bool:
    """Return True if callable ``fn`` accepts keyword argument ``kwarg``."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if kwarg in params:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def _is_memory_graph_node(node: Mapping[str, Any]) -> bool:
    """Return True if a graph node represents a `MEMORY` entity."""
    if str(node.get("entity_type") or "").upper() == "MEMORY":
        return True
    labels = node.get("labels")
    if isinstance(labels, (list, tuple, set, frozenset)) and any(
        str(lbl).upper() == "MEMORY" for lbl in labels
    ):
        return True
    props = node.get("properties")
    return isinstance(props, Mapping) and str(props.get("entity_type") or "").upper() == "MEMORY"


def _extract_provenance_anchor_ids(prov: Mapping[str, Any]) -> list[str]:
    """Return deduplicated provenance anchor entity IDs for L2 GraphRAG expansion."""
    anchors: list[str] = []
    origin = prov.get("origin")
    if isinstance(origin, Mapping):
        for key in ("plan_id", "chg_id", "doc_id"):
            val = str(origin.get(key) or "").strip()
            if val:
                anchors.append(val)
    if doc_id := str(prov.get("doc_id") or "").strip():
        anchors.append(doc_id)
    return list(dict.fromkeys(anchors))


class AccessSurface:
    """Authorized, scoped, audited read/write interface for all agents."""

    def __init__(
        self,
        repository: Repository,
        *,
        graph: GraphPort | None = None,
        llm: LLMPort | None = None,
        storage: StoragePort | None = None,
        cache: CachePort | None = None,
        events: EventsPort | None = None,
        vector: Any = None,
        telemetry_batcher: RetrievalTelemetryBatcher | None = None,
    ) -> None:
        self._repo = repository
        self._graph = graph
        self._llm = llm
        self._storage = storage
        self._cache = cache
        self._events = events
        self._vector = vector
        has_flush_batch = (
            isinstance(repository, Repository)
            or "flush_retrieval_batch" in type(repository).__dict__
            or "flush_retrieval_batch" in getattr(repository, "__dict__", {})
        )
        self._telemetry_batcher: RetrievalTelemetryBatcher | None = (
            telemetry_batcher
            if telemetry_batcher is not None
            else (RetrievalTelemetryBatcher(repository) if has_flush_batch else None)
        )
        self._distill_cooldowns: dict[tuple[str, str], float] = {}

    async def _close_telemetry(self) -> None:
        """Flush any buffered async retrieval telemetry cleanly."""
        if self._telemetry_batcher is not None:
            await self._telemetry_batcher.aclose()

    async def _embed_query_cached(self, query: str) -> Sequence[float] | None:
        if self._llm is None or not query or not query.strip():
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
                get_telemetry().record_counter("engramory.cache.hits", 1.0, {"tier": "embed"})
                get_telemetry().record_counter("engramory.embed.cache_saved", 1.0)
                return cached
            get_telemetry().record_counter("engramory.cache.misses", 1.0, {"tier": "embed"})
        try:
            vecs = await self._llm.embed(texts=[query])
            if vecs and len(vecs[0]) == EMBEDDING_DIMS:
                packed = pack_embedding_f32(vecs[0])
                if self._cache is not None and packed is not None:
                    await self._cache.set(key=ck, value=packed, ttl_seconds=EMBED_TTL_SECONDS)
                return vecs[0]
        except Exception:  # noqa: BLE001  # reason: embedding failure must fall back to lexical/recency retrieval
            return None
        return None

    async def _read_l1_filtered(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        project_id: str | None,
        domain_id: str | None,
        allowed_scopes: Sequence[str],
        brain_variant: str | None = None,
        specialization: str | None = None,
        session_id: str | None = None,
        exclude_episode_ids: frozenset[str] = frozenset(),
        query: str = "",
        limit: int = 20,
    ) -> list[tuple[dict[str, Any], float]]:
        records = await read_l1_episodes(
            self._cache,
            tenant_id=tenant_id,
            agent_id=agent_id,
            project_id=project_id,
            session_id=session_id,
            limit=max(limit, 50),
        )
        has_recent_fn = (
            isinstance(self._repo, Repository)
            or "get_recent_unreflected_episodes" in type(self._repo).__dict__
            or "get_recent_unreflected_episodes" in getattr(self._repo, "__dict__", {})
        )
        if not records and has_recent_fn:
            pg_eps = await self._repo.get_recent_unreflected_episodes(
                tenant_id=tenant_id,
                agent_id=agent_id,
                project_id=project_id,
                domain_id=domain_id,
                scopes=allowed_scopes,
                brain_variant=brain_variant,
                specialization=specialization,
                session_id=session_id,
                limit=min(100, max(limit, 50)),
            )
            records = [
                episode_to_l1_record(episode_id=str(ep.id), episode=ep)
                for ep in pg_eps
                if ep.id is not None
            ]
        return filter_l1_records(
            records,
            tenant_id=tenant_id,
            agent_id=agent_id,
            project_id=project_id,
            domain_id=domain_id,
            allowed_scopes=allowed_scopes,
            brain_variant=brain_variant,
            specialization=specialization,
            session_id=session_id,
            exclude_episode_ids=exclude_episode_ids,
            query=query,
        )[:limit]

    async def audit_denial(self, ctx: ActorContext, action: str, reason: str) -> None:
        """Emit an explicit security denial AuditRecord (SPEC-01 / EARS.01.03.b050)."""
        await self._repo.record_audit(
            tenant_id=ctx.tenant_id,
            agent_id=ctx.agent_id,
            project_id=ctx.project_id,
            action=action,
            allowed=False,
            reason=reason,
        )

    async def _expand_neighbors_with_fallback(
        self,
        *,
        id: str,
        tenant_id: str,
        rel: str | None = None,
        depth: int = 1,
        project_id: str | None = None,
        domain_id: str | None = None,
        allowed_scopes: Sequence[str] | None = None,
        agent_id: str | None = None,
    ) -> Sequence[Mapping[str, Any]]:
        """Query Neo4j primary graph adapter and fall back to PostgreSQL recursive CTE."""
        hits: Sequence[Mapping[str, Any]] = []
        if self._graph is not None:
            try:
                g_kwargs: dict[str, Any] = {
                    "id": id,
                    "rel": rel,
                    "depth": depth,
                    "tenant_id": tenant_id,
                    "project_id": project_id,
                    "domain_id": domain_id,
                    "allowed_scopes": allowed_scopes,
                }
                if _accepts_kwarg(self._graph.neighbors, "agent_id"):
                    g_kwargs["agent_id"] = agent_id
                hits = await self._graph.neighbors(**g_kwargs)
            except Exception as exc:
                logger.debug("Graph adapter neighbors query failed for %s: %s", id, exc)
        if not hits and hasattr(self._repo, "find_neighbors"):
            try:
                r_kwargs: dict[str, Any] = {
                    "id": id,
                    "tenant_id": tenant_id,
                    "rel": rel,
                    "depth": depth,
                    "project_id": project_id,
                    "domain_id": domain_id,
                    "allowed_scopes": allowed_scopes,
                }
                if _accepts_kwarg(self._repo.find_neighbors, "agent_id"):
                    r_kwargs["agent_id"] = agent_id
                hits = await self._repo.find_neighbors(**r_kwargs)
            except StoreUnavailable:
                raise
            except Exception as exc:
                logger.debug("Repository find_neighbors fallback failed for %s: %s", id, exc)
        return hits

    async def _decide(
        self, ctx: ActorContext, action: str, target: TargetScope, note: str | None = None
    ) -> AuthzDecision:
        """Authorize and audit; raise AuthzError on deny (after the audit lands).

        ``note`` appends caller-supplied context (e.g. a forget reason) to the
        audited decision reason — one audit row per decision, never a second.
        """
        decision = authorize(ctx, action, target)
        reason = decision.reason if note is None else f"{decision.reason}: {note}"
        await self._repo.record_audit(
            tenant_id=ctx.tenant_id,
            agent_id=ctx.agent_id,
            project_id=ctx.project_id,
            action=action,
            allowed=decision.allowed,
            reason=reason,
        )
        if not decision.allowed:
            raise AuthzError(f"{action}: {decision.reason}")
        return decision

    async def _enforce_domain_boundary(
        self, ctx: ActorContext, action: str, requested_domain_id: str | None
    ) -> str | None:
        """Prevent a Virtual Employee from spoofing an unauthorized domain_id
        unless granted tenant-wide 'space' scope (or 'domain' scope when unbound)."""
        if requested_domain_id is not None and requested_domain_id != ctx.domain_id:
            if ctx.domain_id is not None and "space" not in ctx.scopes:
                await self._repo.record_audit(
                    tenant_id=ctx.tenant_id,
                    agent_id=ctx.agent_id,
                    project_id=ctx.project_id,
                    action=action,
                    allowed=False,
                    reason=(
                        f"out_of_scope: cross-department domain_id override ({requested_domain_id})"
                    ),
                )
                raise AuthzError(
                    "out_of_scope: cross-department domain_id override requires space scope"
                )
            if ctx.domain_id is None and "domain" not in ctx.scopes and "space" not in ctx.scopes:
                await self._repo.record_audit(
                    tenant_id=ctx.tenant_id,
                    agent_id=ctx.agent_id,
                    project_id=ctx.project_id,
                    action=action,
                    allowed=False,
                    reason=(
                        f"out_of_scope: domain_id override without domain/space scope "
                        f"({requested_domain_id})"
                    ),
                )
                raise AuthzError("out_of_scope: domain_id override requires domain or space scope")
        return requested_domain_id if requested_domain_id is not None else ctx.domain_id

    async def memory_search(
        self,
        ctx: ActorContext,
        query: str,
        *,
        scope: str = "agent",
        tenant_id: str | None = None,
        domain_id: str | None = None,
        brain_variant: str | None = None,
        specialization: str | None = None,
        memory_types: Sequence[str] | None = None,
        k: int = 8,
        token_budget: int | None = DEFAULT_TOKEN_BUDGET,
        expand_graph: bool = False,
        include_knowledge: bool = False,
        include_recent_l1: bool = True,
    ) -> list[MemoryHit]:
        """Scoped retrieval of distilled memory + L1 working memory + optional L0 KB."""
        norm_types = normalize_memory_types(memory_types)
        target = TargetScope(tenant_id=tenant_id or ctx.tenant_id, scope=scope)
        await self._decide(ctx, "memory_search", target)
        eff_domain_id = await self._enforce_domain_boundary(ctx, "memory_search", domain_id)
        levels = _granted_levels(scope, ctx.scopes)
        max_hits = max(1, min(k, MAX_K))
        eff_token_budget = _clamp_token_budget(token_budget)
        epoch = await get_or_init_epoch(self._cache, target.tenant_id)
        l2_ck = (
            l2_search_key(
                tenant_id=target.tenant_id,
                epoch=epoch,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                domain_id=eff_domain_id,
                scopes=levels,
                brain_variant=brain_variant,
                specialization=specialization,
                memory_types=norm_types,
                k=max_hits,
                token_budget=eff_token_budget,
                expand_graph=expand_graph,
                query=query,
            )
            if epoch is not None and self._cache is not None
            else None
        )
        kept = (
            deserialize_kept_rows(await self._cache.get(key=l2_ck))
            if (l2_ck is not None and self._cache is not None)
            else None
        )
        if l2_ck is not None and self._cache is not None:
            metric = "engramory.cache.hits" if kept is not None else "engramory.cache.misses"
            get_telemetry().record_counter(metric, 1.0, {"tier": "l2"})
        query_vec: Sequence[float] | None = None
        budget = eff_token_budget
        if kept is None:
            query_vec = await self._embed_query_cached(query)
            repo_query_kwargs: dict[str, Any] = {
                "tenant_id": target.tenant_id,
                "agent_id": ctx.agent_id,
                "project_id": ctx.project_id,
                "domain_id": eff_domain_id,
                "k": max_hits,
                "query": query,
                "query_vec": query_vec,
                "scopes": levels,
                "brain_variant": brain_variant,
                "specialization": specialization,
            }
            if norm_types is not None:
                repo_query_kwargs["memory_types"] = norm_types
            has_scored = (
                isinstance(self._repo, Repository)
                or "get_memories_scored" in type(self._repo).__dict__
                or "get_memories_scored" in getattr(self._repo, "__dict__", {})
            )
            if has_scored:
                scored_memories = await self._repo.get_memories_scored(**repo_query_kwargs)
            else:
                plain_memories = await self._repo.get_memories(**repo_query_kwargs)
                scored_memories = [(m, float(m.confidence)) for m in plain_memories]
            kept = []
            for memory, relevance in scored_memories:
                if memory.id is None:
                    raise RuntimeError("hydrated memory missing id")
                prov = thaw_mapping(memory.provenance)
                if budget is not None and _hit_token_count(memory.summary, prov) > budget:
                    continue
                if expand_graph:
                    related_ids: list[str] = []
                    for anchor_id in (memory.id, *_extract_provenance_anchor_ids(prov)):
                        neighbors = await self._expand_neighbors_with_fallback(
                            id=anchor_id,
                            tenant_id=target.tenant_id,
                            depth=1,
                            project_id=ctx.project_id,
                            domain_id=eff_domain_id,
                            allowed_scopes=levels,
                            agent_id=ctx.agent_id,
                        )
                        for n in neighbors:
                            nid = n.get("id")
                            if nid is not None and str(nid) not in related_ids:
                                related_ids.append(str(nid))
                    if related_ids:
                        prov["related_entities"] = related_ids
                tokens = _hit_token_count(memory.summary, prov)
                if budget is not None:
                    if tokens > budget:
                        continue
                    budget -= tokens
                rel_val = float(relevance)
                kept.append(
                    (
                        memory.id,
                        memory.summary,
                        rel_val,
                        prov,
                        tokens,
                        memory.type,
                        rel_val,
                        float(memory.confidence),
                    )
                )
            if l2_ck is not None and self._cache is not None:
                await self._cache.set(
                    key=l2_ck,
                    value=serialize_kept_rows(kept),
                    ttl_seconds=SEARCH_TTL_SECONDS,
                )
        elif budget is not None:
            budget = max(0, budget - sum(int(row[4]) for row in kept))
        if self._telemetry_batcher is not None:
            retrieval_ids = self._telemetry_batcher.enqueue(
                memory_ids=[m[0] for m in kept],
                tenant_id=target.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
            )
        else:
            retrieval_ids = await self._repo.log_retrievals(
                memory_ids=[m[0] for m in kept],
                tenant_id=target.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
            )
        hits = [
            MemoryHit(
                memory_id=memory_id,
                summary=summary,
                score=score,
                provenance=provenance,
                retrieval_id=retrieval_id,
                token_count=tokens,
                memory_type=mtype,
                relevance_score=rel_score,
                confidence=conf,
            )
            for (
                memory_id,
                summary,
                score,
                provenance,
                tokens,
                mtype,
                rel_score,
                conf,
            ), retrieval_id in zip(kept, retrieval_ids, strict=True)
        ]
        if (
            include_recent_l1
            and (norm_types is None or "episodic" in norm_types)
            and len(hits) < max_hits
            and (budget is None or budget > 0)
        ):
            seen_ep_ids = frozenset(
                str(h.provenance.get("episode_id"))
                for h in hits
                if isinstance(h.provenance, Mapping) and h.provenance.get("episode_id")
            )
            l1_matches = await self._read_l1_filtered(
                tenant_id=target.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                domain_id=eff_domain_id,
                allowed_scopes=levels,
                brain_variant=brain_variant,
                specialization=specialization,
                exclude_episode_ids=seen_ep_ids,
                query=query,
                limit=max_hits - len(hits),
            )
            for rec, l1_score in l1_matches:
                ep_id = str(rec["episode_id"])
                ep_text = str(rec["content"])
                l1_prov: dict[str, Any] = {
                    "source": "l1_working_memory",
                    "episode_id": ep_id,
                    "kind": str(rec.get("kind") or "note"),
                    "scope": str(rec.get("scope") or "agent"),
                }
                if rec.get("brain_variant"):
                    l1_prov["brain_variant"] = rec["brain_variant"]
                if rec.get("specializations"):
                    l1_prov["specializations"] = list(rec["specializations"])
                if rec.get("session_id"):
                    l1_prov["session_id"] = rec["session_id"]
                tokens = _hit_token_count(ep_text, l1_prov)
                if budget is not None:
                    if tokens > budget:
                        continue
                    budget -= tokens
                hits.append(
                    MemoryHit(
                        memory_id=f"ep:{ep_id}",
                        summary=ep_text,
                        score=l1_score,
                        provenance=l1_prov,
                        retrieval_id=f"ep-ret:{ep_id}",
                        token_count=tokens,
                        memory_type="episodic",
                        relevance_score=l1_score,
                        confidence=0.5,
                    )
                )
                if len(hits) >= max_hits:
                    break
        if include_knowledge and len(hits) < max_hits and (budget is None or budget > 0):
            kb_scope = "project" if scope == "agent" and "project" in ctx.scopes else scope
            if kb_scope in ("project", "domain", "space") and kb_scope in ctx.scopes:
                kb_sections = await self.knowledge_search(
                    ctx,
                    query,
                    query_vec=query_vec,
                    scope=kb_scope,
                    expand_graph=expand_graph,
                    limit=max(1, max_hits - len(hits)),
                )
                for sec in kb_sections:
                    kb_prov: dict[str, Any] = {
                        "source": "knowledge_base",
                        "doc_id": sec.doc_id,
                        "citation": sec.citation,
                        "modality": sec.modality,
                        "blob_uri": sec.blob_uri,
                        "media_metadata": thaw_mapping(sec.media_metadata),
                    }
                    tokens = _hit_token_count(sec.text, kb_prov)
                    if budget is not None:
                        if tokens > budget:
                            continue
                        budget -= tokens
                    hits.append(
                        MemoryHit(
                            memory_id=f"kb:{sec.id}",
                            summary=sec.text,
                            score=1.0,
                            provenance=kb_prov,
                            retrieval_id=f"kb-ret:{sec.id}",
                            token_count=tokens,
                            memory_type="semantic",
                            relevance_score=1.0,
                            confidence=1.0,
                        )
                    )
                    if len(hits) >= max_hits:
                        break
        return hits

    async def graph_neighbors(
        self,
        ctx: ActorContext,
        *,
        id: str,
        rel: str | None = None,
        depth: int = 1,
        scope: str = "project",
        domain_id: str | None = None,
    ) -> Sequence[Mapping[str, Any]]:
        """Retrieve connected graph neighbors for an entity (ADR-03 / GraphPort + PG fallback)."""
        target = TargetScope(tenant_id=ctx.tenant_id, scope=scope)
        await self._decide(ctx, "graph_neighbors", target)
        eff_domain_id = await self._enforce_domain_boundary(ctx, "graph_neighbors", domain_id)
        eff_project_id = ctx.project_id if scope in ("agent", "project") else None
        return await self._expand_neighbors_with_fallback(
            id=id,
            tenant_id=ctx.tenant_id,
            rel=rel,
            depth=depth,
            project_id=eff_project_id,
            domain_id=eff_domain_id,
            allowed_scopes=sorted(ctx.scopes),
            agent_id=ctx.agent_id,
        )

    async def context_slice(
        self,
        ctx: ActorContext,
        *,
        task_id: str,
        depth: int = 6,
        scope: str = "project",
        domain_id: str | None = None,
        layers: Sequence[str] | None = None,
        max_tokens: int = 2000,
    ) -> Sequence[Mapping[str, Any]]:
        """Retrieve upstream contract closure (ancestors) for an SDD task node."""
        target = TargetScope(tenant_id=ctx.tenant_id, scope=scope)
        await self._decide(ctx, "context_slice", target)
        eff_domain_id = await self._enforce_domain_boundary(ctx, "context_slice", domain_id)
        eff_project_id = ctx.project_id if scope in ("agent", "project") else None
        allowed = sorted(ctx.scopes)
        hits: Sequence[Mapping[str, Any]] = []
        if self._graph is not None:
            try:
                anc_kwargs: dict[str, Any] = {
                    "id": task_id,
                    "depth": depth,
                    "tenant_id": ctx.tenant_id,
                    "project_id": eff_project_id,
                    "domain_id": eff_domain_id,
                    "allowed_scopes": allowed,
                }
                if _accepts_kwarg(self._graph.ancestors, "agent_id"):
                    anc_kwargs["agent_id"] = ctx.agent_id
                if _accepts_kwarg(self._graph.ancestors, "exclude_memory"):
                    anc_kwargs["exclude_memory"] = True
                hits = await self._graph.ancestors(**anc_kwargs)
            except Exception:
                logger.debug("Graph adapter ancestors query failed, falling back to PostgreSQL CTE")
        if not hits:
            r_anc_kwargs: dict[str, Any] = {
                "id": task_id,
                "tenant_id": ctx.tenant_id,
                "depth": depth,
                "project_id": eff_project_id,
                "domain_id": eff_domain_id,
                "allowed_scopes": allowed,
            }
            if _accepts_kwarg(self._repo.find_ancestors, "agent_id"):
                r_anc_kwargs["agent_id"] = ctx.agent_id
            if _accepts_kwarg(self._repo.find_ancestors, "exclude_memory"):
                r_anc_kwargs["exclude_memory"] = True
            hits = await self._repo.find_ancestors(**r_anc_kwargs)
        hits = [h for h in hits if not _is_memory_graph_node(h)]

        # 1. Filter by requested layers if specified
        if layers:
            allowed_layers = {layer_name.upper() for layer_name in layers}
            hits = [h for h in hits if _extract_layer_prefix(h) in allowed_layers]

        # 2. Sort topologically from root requirements down to immediate specifications
        sorted_hits = sorted(
            hits,
            key=lambda n: (
                LAYER_ORDER.get(_extract_layer_prefix(n), 99),
                str(n.get("id", "")),
            ),
        )

        # 3. Budget tokens if max_tokens is provided
        budget = max_tokens
        kept: list[Mapping[str, Any]] = []
        for h in sorted_hits:
            props = h.get("properties", {})
            text_len = len(str(h.get("id", ""))) + len(str(props))
            approx_tokens = max(1, text_len // 4)
            if approx_tokens > budget and kept:
                break
            budget -= approx_tokens
            kept.append(h)

        return kept

    async def blast_radius(
        self,
        ctx: ActorContext,
        *,
        doc_id: str,
        depth: int = 6,
        scope: str = "project",
        domain_id: str | None = None,
    ) -> Sequence[Mapping[str, Any]]:
        """Retrieve downstream dependent nodes (descendants) affected by a change."""
        target = TargetScope(tenant_id=ctx.tenant_id, scope=scope)
        await self._decide(ctx, "blast_radius", target)
        eff_domain_id = await self._enforce_domain_boundary(ctx, "blast_radius", domain_id)
        eff_project_id = ctx.project_id if scope in ("agent", "project") else None
        allowed = sorted(ctx.scopes)
        if self._graph is not None:
            try:
                desc_kwargs: dict[str, Any] = {
                    "id": doc_id,
                    "depth": depth,
                    "tenant_id": ctx.tenant_id,
                    "project_id": eff_project_id,
                    "domain_id": eff_domain_id,
                    "allowed_scopes": allowed,
                }
                if _accepts_kwarg(self._graph.descendants, "agent_id"):
                    desc_kwargs["agent_id"] = ctx.agent_id
                if _accepts_kwarg(self._graph.descendants, "exclude_memory"):
                    desc_kwargs["exclude_memory"] = True
                hits = [
                    h
                    for h in await self._graph.descendants(**desc_kwargs)
                    if not _is_memory_graph_node(h)
                ]
                if hits:
                    return hits
            except Exception:
                logger.debug(
                    "Graph adapter descendants query failed, falling back to PostgreSQL CTE"
                )
        r_desc_kwargs: dict[str, Any] = {
            "id": doc_id,
            "tenant_id": ctx.tenant_id,
            "depth": depth,
            "project_id": eff_project_id,
            "domain_id": eff_domain_id,
            "allowed_scopes": allowed,
        }
        if _accepts_kwarg(self._repo.find_descendants, "agent_id"):
            r_desc_kwargs["agent_id"] = ctx.agent_id
        if _accepts_kwarg(self._repo.find_descendants, "exclude_memory"):
            r_desc_kwargs["exclude_memory"] = True
        return [
            h
            for h in await self._repo.find_descendants(**r_desc_kwargs)
            if not _is_memory_graph_node(h)
        ]

    async def memory_recent_episodes(
        self,
        ctx: ActorContext,
        *,
        scope: str = "agent",
        session_id: str | None = None,
        domain_id: str | None = None,
        brain_variant: str | None = None,
        specialization: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Return recent unreflected L1 episodes from Valkey ring with PG cold fallback."""
        await self._decide(
            ctx,
            "memory_recent_episodes",
            TargetScope(tenant_id=ctx.tenant_id, scope=scope),
        )
        eff_domain_id = await self._enforce_domain_boundary(
            ctx, "memory_recent_episodes", domain_id
        )
        levels = _granted_levels(scope, ctx.scopes)
        max_limit = max(1, min(int(limit), MAX_K))
        matches = await self._read_l1_filtered(
            tenant_id=ctx.tenant_id,
            agent_id=ctx.agent_id,
            project_id=ctx.project_id,
            domain_id=eff_domain_id,
            allowed_scopes=levels,
            brain_variant=brain_variant,
            specialization=specialization,
            session_id=session_id,
            limit=max_limit,
        )
        return [rec for rec, _score in matches]

    async def memory_add(
        self,
        ctx: ActorContext,
        *,
        content: str,
        kind: str = "note",
        scope: str = "agent",
        domain_id: str | None = None,
        specializations: Sequence[str] | None = None,
        brain_variant: str | None = None,
        type_hint: str | None = None,
        session_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> str:
        """Append an episode in the caller's scope (idempotent by content hash)."""
        if len(content.encode("utf-8")) > MAX_CONTENT_BYTES:
            raise ValueError(f"content exceeds {MAX_CONTENT_BYTES} bytes")
        hint_clean: str | None = None
        if type_hint is not None:
            hint_clean = type_hint.strip().lower()
            if hint_clean not in MEMORY_TYPES:
                raise ValidationError(
                    f"Unsupported type_hint {type_hint!r}; expected one of {sorted(MEMORY_TYPES)}"
                )
        if metadata:
            _validate_metadata_size(metadata, "episode metadata")
        await self._decide(ctx, "memory_add", TargetScope(tenant_id=ctx.tenant_id, scope=scope))
        eff_domain_id = await self._enforce_domain_boundary(ctx, "memory_add", domain_id)
        merged_meta: dict[str, Any] = {
            k: v
            for k, v in (dict(metadata) if metadata else {}).items()
            if k not in _RESERVED_EPISODE_METADATA_KEYS
        }
        merged_meta["scope"] = scope
        if scope == "space":
            merged_meta["_verified_space_scope"] = True
        if ctx.is_persona:
            merged_meta["agent_role"] = ctx.agent_role or "persona"
            if ctx.persona_instance_id:
                merged_meta["persona_instance_id"] = ctx.persona_instance_id
        if specializations is not None:
            specs_clean = list(
                dict.fromkeys(str(s).strip() for s in specializations if str(s).strip())
            )
            if specs_clean:
                merged_meta["specializations"] = specs_clean
        if brain_variant is not None and brain_variant.strip():
            merged_meta["brain_variant"] = brain_variant.strip()
        if hint_clean is not None:
            merged_meta["type_hint"] = hint_clean
        eff_session = session_id.strip() if session_id and session_id.strip() else None
        if eff_session is not None:
            merged_meta["session_id"] = eff_session
        try:
            vetted_content = inspect_memory_write(
                content,
                tenant_id=ctx.tenant_id,
                writer_agent_id=ctx.agent_id,
                target="episodes",
            )
            if merged_meta:
                inspect_memory_write(
                    json.dumps(merged_meta, sort_keys=True),
                    tenant_id=ctx.tenant_id,
                    writer_agent_id=ctx.agent_id,
                    target="episodes:metadata",
                )
        except MemoryPoisoningError as exc:
            await self.audit_denial(ctx, "memory_add", f"poisoning_rejected: {exc}")
            raise GovernedWriteRejected(str(exc)) from exc
        episode = Episode(
            agent_id=ctx.agent_id,
            content_raw=vetted_content,
            project_id=ctx.project_id,
            domain_id=eff_domain_id,
            tenant_id=ctx.tenant_id,
            kind=kind,
            metadata=merged_meta,
        )
        ep_id = await self._repo.add_episode(episode)
        await push_l1_episode(
            self._cache, episode_id=ep_id, episode=episode, session_id=eff_session
        )
        await publish_reflect_wake(
            self._events,
            tenant_id=ctx.tenant_id,
            agent_id=ctx.agent_id,
            episode_id=ep_id,
            project_id=ctx.project_id,
            kind=kind,
        )
        await bump_epoch(self._cache, ctx.tenant_id)
        return ep_id

    async def memory_feedback(self, ctx: ActorContext, retrieval_id: str, outcome: str) -> None:
        """Record a retrieval outcome (useful | not_useful | harmful) — enforces ownership
        and shared-scope quorum."""
        await self._decide(
            ctx, "memory_feedback", TargetScope(tenant_id=ctx.tenant_id, scope="agent")
        )
        if retrieval_id.startswith("kb-ret:"):
            raise ValidationError(
                "memory_feedback requires an L2 memory retrieval_id, not a kb_section hit"
            )
        if retrieval_id.startswith("ep-ret:"):
            raise ValidationError(
                "memory_feedback requires an L2 memory retrieval_id, not an L1 episode hit"
            )
        if self._telemetry_batcher is not None:
            await self._telemetry_batcher.flush_for_retrieval(retrieval_id)
        try:
            await self._repo.record_feedback(
                retrieval_id,
                outcome,
                tenant_id=ctx.tenant_id,
                caller_agent_id=ctx.agent_id,
                allow_space_override=("space" in ctx.scopes),
            )
        except PermissionError as exc:
            await self.audit_denial(ctx, "memory_feedback", f"out_of_scope: {exc}")
            raise AuthzError(f"memory_feedback: {exc}") from exc
        await bump_epoch(self._cache, ctx.tenant_id)

    async def memory_distill(
        self,
        ctx: ActorContext,
        *,
        brain_variant: str | None = None,
        consolidate_after: bool = True,
    ) -> dict[str, Any]:
        """Trigger self-scoped immediate reflection + consolidation for the caller agent (G4)."""
        from engramory.workers.distillation import consolidate, reflect

        target = TargetScope(tenant_id=ctx.tenant_id, scope="agent")
        await self._decide(ctx, "memory_distill", target)

        cooldown_sec = max(
            0, int(os.getenv("ENGRAMORY_DISTILL_COOLDOWN_SEC", str(DISTILL_COOLDOWN_SECONDS)))
        )
        allowed = await check_distill_cooldown(
            self._cache,
            tenant_id=ctx.tenant_id,
            agent_id=ctx.agent_id,
            cooldown_seconds=cooldown_sec,
        )
        if allowed is None and cooldown_sec > 0:
            cd_key = (ctx.tenant_id, ctx.agent_id)
            now_mono = time.monotonic()
            prev = self._distill_cooldowns.get(cd_key)
            if prev is not None and (now_mono - prev) < cooldown_sec:
                allowed = False
            else:
                self._distill_cooldowns[cd_key] = now_mono
                allowed = True
        if allowed is False:
            return {
                "created": 0,
                "merged": 0,
                "expired": 0,
                "tenant_id": ctx.tenant_id,
                "agent_id": ctx.agent_id,
                "rate_limited": True,
            }

        created = await reflect(
            self._repo,
            tenant_id=ctx.tenant_id,
            agent_id=ctx.agent_id,
            llm=self._llm,
            vector=self._vector,
            cache=self._cache,
            graph=self._graph,
            brain_variant=brain_variant,
        )
        merged = 0
        expired = 0
        if consolidate_after:
            cstats = await consolidate(
                self._repo,
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                scope="agent",
                cache=self._cache,
            )
            merged = cstats.merged
            expired = cstats.expired
        return {
            "created": created,
            "merged": merged,
            "expired": expired,
            "tenant_id": ctx.tenant_id,
            "agent_id": ctx.agent_id,
            "rate_limited": False,
        }

    async def memory_forget(
        self,
        ctx: ActorContext,
        memory_id: str,
        *,
        reason: str,
        superseded_by: str | None = None,
    ) -> None:
        """Retire a memory in the caller's authorized scope/ownership boundary."""
        await self._decide(
            ctx,
            "memory_forget",
            TargetScope(tenant_id=ctx.tenant_id, scope="agent"),
            note=reason,
        )
        retire_kwargs: dict[str, Any] = {
            "tenant_id": ctx.tenant_id,
            "caller_agent_id": ctx.agent_id,
            "caller_project_id": ctx.project_id,
            "caller_domain_id": ctx.domain_id,
            "allowed_scopes": sorted(ctx.scopes),
        }
        if superseded_by is not None:
            retire_kwargs["superseded_by"] = superseded_by
        if isinstance(self._repo, Repository) or superseded_by is not None:
            retire_kwargs["reason"] = reason
        try:
            await self._repo.retire_memory(
                memory_id,
                **retire_kwargs,
            )
        except PermissionError as exc:
            await self.audit_denial(ctx, "memory_forget", f"out_of_scope: {exc}")
            raise AuthzError(f"memory_forget: {exc}") from exc
        await bump_epoch(self._cache, ctx.tenant_id)

    async def memory_supersede(
        self,
        ctx: ActorContext,
        *,
        old_memory_id: str,
        summary: str,
        reason: str,
        type: str | None = None,
        scope: str | None = None,
        confidence: float | None = None,
        brain_variant: str | None = None,
        specializations: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Atomically supersede an existing active memory with a replacement Memory."""
        clean_summary = summary.strip()
        clean_reason = reason.strip()
        if not clean_summary:
            raise ValidationError("memory_supersede summary must not be empty")
        if len(clean_summary.encode("utf-8")) > MAX_CONTENT_BYTES:
            raise ValidationError(f"summary exceeds {MAX_CONTENT_BYTES} bytes")
        if not clean_reason:
            raise ValidationError("memory_supersede reason must not be empty")

        eff_type: str | None = None
        if type is not None:
            eff_type = type.strip().lower()
            if eff_type not in MEMORY_TYPES:
                raise ValidationError(
                    f"Unsupported memory type {type!r}; expected one of {sorted(MEMORY_TYPES)}"
                )
        eff_conf: float | None = None
        if confidence is not None:
            eff_conf = float(confidence)
            if not math.isfinite(eff_conf) or not (0.0 <= eff_conf <= 1.0):
                raise ValidationError("confidence must be finite and within [0.0, 1.0]")

        initial_scope = scope or "agent"
        await self._decide(
            ctx,
            "memory_supersede",
            TargetScope(tenant_id=ctx.tenant_id, scope=initial_scope),
            note=clean_reason,
        )
        old_mem = await self._repo.get_memory(old_memory_id, tenant_id=ctx.tenant_id)
        if old_mem is None or old_mem.valid_to is not None:
            raise KeyError(old_memory_id)

        eff_scope = scope or old_mem.scope
        if old_mem.scope != initial_scope:
            await self._decide(
                ctx,
                "memory_supersede",
                TargetScope(tenant_id=ctx.tenant_id, scope=old_mem.scope),
                note=clean_reason,
            )
        eff_domain_id = await self._enforce_domain_boundary(
            ctx, "memory_supersede", old_mem.domain_id or ctx.domain_id
        )

        try:
            vetted_summary = inspect_memory_write(
                clean_summary,
                tenant_id=ctx.tenant_id,
                writer_agent_id=ctx.agent_id,
                target="memories",
            )
            vetted_reason = inspect_memory_write(
                clean_reason,
                tenant_id=ctx.tenant_id,
                writer_agent_id=ctx.agent_id,
                target="memories:supersede_reason",
            )
        except MemoryPoisoningError as exc:
            await self.audit_denial(ctx, "memory_supersede", f"poisoning_rejected: {exc}")
            raise GovernedWriteRejected(str(exc)) from exc

        vec: Sequence[float] | None = None
        emb_model = "none/interim-reflect"
        emb_dims: int | None = None
        if self._llm is not None:
            try:
                vecs = await self._llm.embed(texts=[vetted_summary])
                if vecs and len(vecs[0]) == 1536:
                    vec = vecs[0]
                    emb_model = next(
                        (
                            val
                            for attr in ("embed_model", "_embed_model", "_default_embed_model")
                            if isinstance((val := getattr(self._llm, attr, None)), str)
                            and val.strip()
                        ),
                        "text-embedding-3-small",
                    )
                    emb_dims = len(vec)
            except Exception:  # noqa: BLE001  # reason: lexical retrieval works when embedder is unavailable
                vec = None

        old_prov = thaw_mapping(old_mem.provenance)
        eff_variant = (
            brain_variant.strip()
            if isinstance(brain_variant, str) and brain_variant.strip()
            else str(old_prov.get("brain_variant") or "default")
        )
        new_prov: dict[str, Any] = {
            "distiller": "supersede-v1",
            "brain_variant": eff_variant,
            "supersedes": old_memory_id,
            "supersede_reason": vetted_reason,
        }
        if specializations is not None:
            specs = list(dict.fromkeys(str(s).strip() for s in specializations if str(s).strip()))
            if specs:
                new_prov["specializations"] = specs
        elif isinstance(old_prov.get("specializations"), list):
            new_prov["specializations"] = list(old_prov["specializations"])

        replacement = Memory(
            content_raw=vetted_summary,
            summary=vetted_summary,
            type=eff_type or old_mem.type,
            embedding_model=emb_model,
            embedding_dims=emb_dims,
            provenance=new_prov,
            confidence=eff_conf if eff_conf is not None else float(old_mem.confidence),
            status="active",
            source_trust="agent",
            agent_id=ctx.agent_id,
            project_id=old_mem.project_id or ctx.project_id,
            domain_id=eff_domain_id,
            tenant_id=ctx.tenant_id,
            scope=eff_scope,
            supersedes=old_memory_id,
        )
        try:
            new_id = await self._repo.supersede_memory(
                old_memory_id,
                replacement,
                tenant_id=ctx.tenant_id,
                embedding=vec,
                reason=vetted_reason,
                caller_agent_id=ctx.agent_id,
                caller_project_id=ctx.project_id,
                caller_domain_id=ctx.domain_id,
                allowed_scopes=sorted(ctx.scopes),
            )
        except PermissionError as exc:
            await self.audit_denial(ctx, "memory_supersede", f"out_of_scope: {exc}")
            raise AuthzError(f"memory_supersede: {exc}") from exc
        await bump_epoch(self._cache, ctx.tenant_id)
        return {
            "old_memory_id": old_memory_id,
            "new_memory_id": new_id,
            "type": replacement.type,
            "scope": eff_scope,
        }

    async def agent_profile_get(self, ctx: ActorContext) -> AgentProfile:
        """Load the caller's own L3 identity profile — never another agent's.
        A fresh store yields a default profile (no error)."""
        await self._decide(
            ctx, "agent_profile_get", TargetScope(tenant_id=ctx.tenant_id, scope="agent")
        )
        pk = profile_key(ctx.tenant_id, ctx.agent_id)
        profile = (
            deserialize_profile(await self._cache.get(key=pk)) if self._cache is not None else None
        )
        if self._cache is not None:
            metric = "engramory.cache.hits" if profile is not None else "engramory.cache.misses"
            get_telemetry().record_counter(metric, 1.0, {"tier": "profile"})
        if profile is None:
            profile = await self._repo.get_agent_profile(ctx.agent_id, tenant_id=ctx.tenant_id)
            if profile is not None and self._cache is not None:
                await self._cache.set(
                    key=pk, value=serialize_profile(profile), ttl_seconds=PROFILE_TTL_SECONDS
                )
        if profile is not None:
            pref_dom = (
                str(profile.standing_preferences.get("department_focus") or "").strip() or None
            )
            if (
                pref_dom is not None
                and ctx.domain_id is not None
                and pref_dom != ctx.domain_id
                and "space" not in ctx.scopes
            ):
                await self._enforce_domain_boundary(ctx, "agent_profile_get", pref_dom)
            return profile
        return AgentProfile(agent_id=ctx.agent_id, tenant_id=ctx.tenant_id)

    async def agent_profile_upsert(
        self,
        ctx: ActorContext,
        *,
        display_name: str | None = None,
        agent_type: str | None = None,
        role: str | None = None,
        domain_id: str | None = None,
        specializations: Sequence[str] | None = None,
        brain_config: Mapping[str, Any] | None = None,
        standing_preferences: Mapping[str, Any] | None = None,
    ) -> AgentProfile:
        """Governed L3 Virtual Employee profile upsert storing agent_type, role,
        department_focus (domain_id), specializations, and brain_config."""
        await self._decide(
            ctx, "agent_profile_upsert", TargetScope(tenant_id=ctx.tenant_id, scope="agent")
        )
        pref_dept = (
            str(standing_preferences.get("department_focus") or "").strip() or None
            if isinstance(standing_preferences, Mapping)
            and standing_preferences.get("department_focus")
            else None
        )
        if standing_preferences:
            _validate_metadata_size(standing_preferences, "standing_preferences")
        if brain_config:
            _validate_metadata_size(brain_config, "brain_config")
        if domain_id is not None and pref_dept is not None and pref_dept != domain_id:
            await self._enforce_domain_boundary(ctx, "agent_profile_upsert", pref_dept)
        eff_domain = await self._enforce_domain_boundary(
            ctx, "agent_profile_upsert", domain_id or pref_dept
        )
        existing = await self._repo.get_agent_profile(ctx.agent_id, tenant_id=ctx.tenant_id)
        merged_prefs: dict[str, Any] = (
            thaw_mapping(existing.standing_preferences) if existing is not None else {}
        )
        if standing_preferences:
            merged_prefs.update(thaw_mapping(standing_preferences))
        if eff_domain is None and pref_dept is not None:
            merged_prefs.pop("department_focus", None)
        eff_agent_type = (
            agent_type or role or merged_prefs.get("agent_type") or merged_prefs.get("role")
        )
        eff_role = role or agent_type or merged_prefs.get("role") or merged_prefs.get("agent_type")
        if eff_agent_type:
            merged_prefs["agent_type"] = str(eff_agent_type).strip()
        if eff_role:
            merged_prefs["role"] = str(eff_role).strip()
        if eff_domain:
            merged_prefs["department_focus"] = str(eff_domain).strip()
        if specializations is not None:
            merged_prefs["specializations"] = list(
                dict.fromkeys(str(s).strip() for s in specializations if str(s).strip())
            )
        if brain_config is not None:
            prev_cfg = (
                thaw_mapping(merged_prefs["brain_config"])
                if isinstance(merged_prefs.get("brain_config"), Mapping)
                else {}
            )
            prev_cfg.update({k: v for k, v in brain_config.items() if v is not None})
            merged_prefs["brain_config"] = prev_cfg

        eff_display = (
            display_name
            if display_name is not None
            else (existing.display_name if existing is not None else ctx.agent_id)
        )
        try:
            vetted_display = inspect_memory_write(
                str(eff_display or ctx.agent_id),
                tenant_id=ctx.tenant_id,
                writer_agent_id=ctx.agent_id,
                target="agent_profiles:display_name",
            )
            if merged_prefs:
                inspect_memory_write(
                    json.dumps(merged_prefs, sort_keys=True),
                    tenant_id=ctx.tenant_id,
                    writer_agent_id=ctx.agent_id,
                    target="agent_profiles:standing_preferences",
                )
        except MemoryPoisoningError as exc:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="agent_profile_upsert",
                allowed=False,
                reason=f"poisoning_rejected: {exc}",
            )
            raise GovernedWriteRejected(str(exc)) from exc

        updated = AgentProfile(
            agent_id=ctx.agent_id,
            display_name=vetted_display,
            standing_preferences=merged_prefs,
            tenant_id=ctx.tenant_id,
        )
        await self._repo.upsert_agent_profile(updated)
        if self._cache is not None:
            await self._cache.delete(key=profile_key(ctx.tenant_id, ctx.agent_id))
        return updated

    async def agent_roster_list(
        self,
        ctx: ActorContext,
        *,
        domain_id: str | None = None,
        agent_type: str | None = None,
        role: str | None = None,
        specialization: str | None = None,
        include_stats: bool = True,
    ) -> list[dict[str, Any]]:
        """List and rank Virtual Employee instances in the caller's tenant."""
        req_scope = "project" if "project" in ctx.scopes else "agent"
        await self._decide(
            ctx, "agent_roster_list", TargetScope(tenant_id=ctx.tenant_id, scope=req_scope)
        )
        eff_domain_id = await self._enforce_domain_boundary(ctx, "agent_roster_list", domain_id)
        query_domain = domain_id if "space" in ctx.scopes and domain_id is None else eff_domain_id
        return await self._repo.list_agent_profiles(
            tenant_id=ctx.tenant_id,
            domain_id=query_domain,
            agent_type=agent_type,
            role=role,
            specialization=specialization,
            include_stats=include_stats,
        )

    async def _validate_judge_attestation(
        self,
        ctx: ActorContext,
        *,
        memory_id: str,
        target_scope: str,
        source_agent_id: str | None,
        approver_type: str,
        verdict_sha256: str,
        attestation: Mapping[str, Any] | None,
    ) -> None:
        """Verify optional Judge verdict attestation envelope bindings and canonical SHA-256."""
        if attestation is None:
            return
        if not isinstance(attestation, Mapping):
            await self.audit_denial(ctx, "memory_promote", "invalid_judge_attestation")
            raise ValidationError("judge_attestation must be a mapping")
        att_mem = attestation.get("memory_id")
        if att_mem is not None and str(att_mem).strip() != memory_id:
            await self.audit_denial(ctx, "memory_promote", "verdict_memory_id_mismatch")
            raise GovernedWriteRejected("memory_promote: judge_attestation memory_id mismatch")
        att_scope = attestation.get("target_scope")
        if att_scope is not None and str(att_scope).strip() != target_scope:
            await self.audit_denial(ctx, "memory_promote", "verdict_target_scope_mismatch")
            raise GovernedWriteRejected("memory_promote: judge_attestation target_scope mismatch")
        att_src_agent = attestation.get("source_agent_id")
        if (
            att_src_agent is not None
            and source_agent_id is not None
            and str(att_src_agent).strip() != source_agent_id
        ):
            await self.audit_denial(ctx, "memory_promote", "verdict_source_agent_mismatch")
            raise GovernedWriteRejected(
                "memory_promote: judge_attestation source_agent_id mismatch"
            )
        att_judge_agent = attestation.get("judge_agent_id")
        if att_judge_agent is not None:
            judge_id = str(att_judge_agent).strip()
            if judge_id != ctx.agent_id or (source_agent_id and judge_id == source_agent_id):
                await self.audit_denial(ctx, "memory_promote", "verdict_judge_agent_sod_mismatch")
                raise GovernedWriteRejected(
                    "memory_promote: judge_attestation judge_agent_id SoD mismatch"
                )
        att_approver = attestation.get("approver_type")
        if att_approver is not None and str(att_approver).strip().lower() != approver_type:
            await self.audit_denial(ctx, "memory_promote", "verdict_approver_type_mismatch")
            raise GovernedWriteRejected("memory_promote: judge_attestation approver_type mismatch")
        att_verdict = attestation.get("verdict")
        if (
            att_verdict is not None
            and str(att_verdict).strip().lower() not in _APPROVED_JUDGE_VERDICTS
        ):
            await self.audit_denial(ctx, "memory_promote", f"verdict_not_approved:{att_verdict}")
            raise GovernedWriteRejected(
                f"memory_promote: judge_attestation verdict not approved: {att_verdict!r}"
            )
        gen_fam = _model_family(
            attestation.get("generator_model_family") or attestation.get("generator_model")
        )
        judge_fam = _model_family(
            attestation.get("judge_model_family") or attestation.get("judge_model")
        )
        if gen_fam and judge_fam and gen_fam == judge_fam:
            await self.audit_denial(ctx, "memory_promote", "verdict_same_model_family_sod")
            raise GovernedWriteRejected(
                "memory_promote: SoD requires cross-family judge_model != generator_model"
            )
        computed = _compute_judge_verdict_sha256(attestation)
        if not hmac.compare_digest(computed, verdict_sha256):
            await self.audit_denial(ctx, "memory_promote", "verdict_sha256_mismatch")
            raise GovernedWriteRejected(
                "memory_promote: judge_verdict_sha256 integrity check failed"
            )

    async def memory_promote(
        self,
        ctx: ActorContext,
        *,
        memory_id: str,
        target_scope: str,
        evidence_ref: str | None,
        target_domain_id: str | None = None,
        target_project_id: str | None = None,
        specializations: Sequence[str] | None = None,
        judge_verdict_sha256: str | None = None,
        approver_type: str | None = None,
        verdict_sha256: str | None = None,
        judge_attestation: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Governed promotion of a validated L2 memory up the ADR-07 scope ladder
        (agent -> project -> domain -> space) with strict source visibility,
        Judge/Steward cross-agent SoD, verdict_sha256 validation, and dedup."""
        from engramory.core.models import Memory

        if target_scope not in {"project", "domain", "space"}:
            raise ValidationError(
                f"target_scope must be one of ('project', 'domain', 'space'): {target_scope!r}"
            )
        await self._decide(
            ctx, "memory_promote", TargetScope(tenant_id=ctx.tenant_id, scope=target_scope)
        )
        if not evidence_ref or not str(evidence_ref).strip():
            await self.audit_denial(ctx, "memory_promote", "missing_evidence_ref")
            raise GovernedWriteRejected("memory_promote requires evidence_ref")

        eff_approver_type: str | None = None
        if approver_type is not None:
            eff_approver_type = str(approver_type).strip().lower()
            if eff_approver_type not in VALID_APPROVER_TYPES:
                await self.audit_denial(
                    ctx, "memory_promote", f"invalid_approver_type:{eff_approver_type}"
                )
                raise GovernedWriteRejected(
                    f"memory_promote: invalid approver_type {approver_type!r}; "
                    f"expected one of {sorted(VALID_APPROVER_TYPES)}"
                )

        try:
            norm_judge_sha = _normalize_verdict_sha256(judge_verdict_sha256)
            norm_alias_sha = _normalize_verdict_sha256(verdict_sha256)
        except (GovernedWriteRejected, ValidationError) as exc:
            await self.audit_denial(ctx, "memory_promote", "invalid_verdict_sha256")
            if isinstance(exc, ValidationError):
                raise
            raise
        if norm_judge_sha and norm_alias_sha and norm_judge_sha != norm_alias_sha:
            await self.audit_denial(ctx, "memory_promote", "conflicting_verdict_sha256")
            raise ValidationError("Conflicting judge_verdict_sha256 and verdict_sha256")
        eff_verdict_sha256 = norm_judge_sha or norm_alias_sha

        source = await self._repo.get_memory(memory_id, tenant_id=ctx.tenant_id)
        if (
            source.status != "active"
            or source.valid_to is not None
            or source.scope not in ctx.scopes
        ):
            await self.audit_denial(ctx, "memory_promote", "out_of_scope")
            raise AuthzError("memory_promote: out_of_scope")

        is_cross_agent = source.agent_id != ctx.agent_id
        if not is_cross_agent:
            if (
                eff_approver_type is not None
                or eff_verdict_sha256 is not None
                or judge_attestation is not None
                or ctx.is_judge_or_steward
            ):
                await self.audit_denial(ctx, "memory_promote", "sod_same_agent_judge_rejected")
                raise GovernedWriteRejected(
                    "memory_promote: SoD violation — judge/steward cannot attest or "
                    "promote own memory"
                )
            src_role = str(source.provenance.get("agent_role") or "").strip().lower()
            if source.provenance.get("persona_instance_id") or src_role in PERSONA_ROLES:
                await self.audit_denial(ctx, "memory_promote", "persona_self_promotion_rejected")
                raise AuthzError("memory_promote: out_of_scope (persona cannot self-promote)")
            scope_visible = (
                source.scope == "agent"
                or (
                    source.scope == "project"
                    and source.project_id is not None
                    and source.project_id == ctx.project_id
                )
                or (
                    source.scope == "domain"
                    and source.domain_id is not None
                    and source.domain_id == ctx.domain_id
                )
                or source.scope == "space"
            )
            if not scope_visible:
                await self.audit_denial(ctx, "memory_promote", "out_of_scope")
                raise AuthzError("memory_promote: out_of_scope")
        else:
            if source.agent_id is None:
                scope_visible = (
                    (
                        source.scope == "project"
                        and source.project_id is not None
                        and source.project_id == ctx.project_id
                    )
                    or (
                        source.scope == "domain"
                        and source.domain_id is not None
                        and source.domain_id == ctx.domain_id
                    )
                    or source.scope == "space"
                )
                if not scope_visible:
                    await self.audit_denial(ctx, "memory_promote", "out_of_scope")
                    raise AuthzError("memory_promote: out_of_scope")
                if (
                    eff_verdict_sha256 is not None
                    or eff_approver_type is not None
                    or judge_attestation is not None
                ):
                    if not eff_approver_type or not eff_verdict_sha256:
                        await self.audit_denial(
                            ctx, "memory_promote", "incomplete_judge_attestation"
                        )
                        raise GovernedWriteRejected(
                            "memory_promote: approver_type and judge_verdict_sha256 "
                            "must both be provided"
                        )
                    await self._validate_judge_attestation(
                        ctx,
                        memory_id=memory_id,
                        target_scope=target_scope,
                        source_agent_id=source.agent_id,
                        approver_type=eff_approver_type,
                        verdict_sha256=eff_verdict_sha256,
                        attestation=judge_attestation,
                    )
            else:
                if not ctx.is_judge_or_steward:
                    await self.audit_denial(ctx, "memory_promote", "out_of_scope")
                    raise AuthzError("memory_promote: out_of_scope")
                if "space" not in ctx.scopes:
                    if source.project_id is not None and source.project_id != ctx.project_id:
                        await self.audit_denial(ctx, "memory_promote", "out_of_scope")
                        raise AuthzError("memory_promote: out_of_scope")
                    if (
                        ctx.domain_id is not None
                        and source.domain_id is not None
                        and source.domain_id != ctx.domain_id
                    ):
                        await self.audit_denial(ctx, "memory_promote", "out_of_scope")
                        raise AuthzError("memory_promote: out_of_scope")
                if eff_approver_type is None:
                    await self.audit_denial(ctx, "memory_promote", "missing_approver_type")
                    raise GovernedWriteRejected(
                        "memory_promote: cross-agent promotion requires approver_type "
                        "('llm_judge', 'human', or 'steward')"
                    )
                if eff_verdict_sha256 is None:
                    await self.audit_denial(ctx, "memory_promote", "missing_verdict_sha256")
                    raise GovernedWriteRejected(
                        "memory_promote: cross-agent promotion requires judge_verdict_sha256"
                    )
                await self._validate_judge_attestation(
                    ctx,
                    memory_id=memory_id,
                    target_scope=target_scope,
                    source_agent_id=source.agent_id,
                    approver_type=eff_approver_type,
                    verdict_sha256=eff_verdict_sha256,
                    attestation=judge_attestation,
                )

        if _LADDER.index(target_scope) < _LADDER.index(source.scope):
            raise ValidationError(
                f"Cannot demote memory from scope {source.scope!r} to {target_scope!r}"
            )

        if "space" not in ctx.scopes:
            if target_project_id is not None and target_project_id != ctx.project_id:
                await self.audit_denial(ctx, "memory_promote", "out_of_scope")
                raise AuthzError("memory_promote: out_of_scope")
            if (
                ctx.domain_id is not None
                and target_domain_id is not None
                and target_domain_id != ctx.domain_id
            ):
                await self.audit_denial(ctx, "memory_promote", "out_of_scope")
                raise AuthzError("memory_promote: out_of_scope")

        if target_scope == "project":
            eff_project_id = (
                target_project_id
                or (source.project_id if is_cross_agent else None)
                or ctx.project_id
                or source.project_id
            )
        else:
            eff_project_id = None
        if target_scope == "domain":
            eff_domain_id = (
                target_domain_id
                or (source.domain_id if is_cross_agent else None)
                or ctx.domain_id
                or source.domain_id
            )
        else:
            eff_domain_id = None
        if target_scope == "project" and not eff_project_id:
            raise ValidationError("memory_promote to scope='project' requires a project_id")
        if target_scope == "domain" and not eff_domain_id:
            raise ValidationError("memory_promote to scope='domain' requires a domain_id")

        src_variant = str(source.provenance.get("brain_variant") or "default")
        existing = await self._repo.find_existing_promoted_memory(
            tenant_id=ctx.tenant_id,
            target_scope=target_scope,
            source_memory_id=memory_id,
            summary=source.summary,
            project_id=eff_project_id,
            domain_id=eff_domain_id,
            brain_variant=src_variant,
        )
        if existing is not None and existing.id is not None:
            replay_res: dict[str, Any] = {
                "promoted_memory_id": existing.id,
                "source_memory_id": memory_id,
                "target_scope": target_scope,
                "domain_id": eff_domain_id,
                "project_id": eff_project_id,
                "idempotent_replay": True,
            }
            if eff_approver_type is not None:
                replay_res["approver_type"] = eff_approver_type
            if eff_verdict_sha256 is not None:
                replay_res["judge_verdict_sha256"] = eff_verdict_sha256
            return replay_res

        try:
            vetted_summary = inspect_memory_write(
                source.summary,
                tenant_id=ctx.tenant_id,
                writer_agent_id=ctx.agent_id,
                target=f"memory_promote:{memory_id}",
            )
            vetted_raw = inspect_memory_write(
                source.content_raw,
                tenant_id=ctx.tenant_id,
                writer_agent_id=ctx.agent_id,
                target=f"memory_promote:{memory_id}",
            )
        except MemoryPoisoningError as exc:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="memory_promote",
                allowed=False,
                reason=f"poisoning_rejected: {exc}",
            )
            raise GovernedWriteRejected(str(exc)) from exc

        new_prov = thaw_mapping(source.provenance)
        new_prov.update(
            {
                "promoted_from_memory_id": memory_id,
                "promoted_from_scope": source.scope,
                "promoted_from_agent_id": source.agent_id,
                "promoted_by_agent_id": ctx.agent_id,
                "evidence_ref": evidence_ref,
            }
        )
        if eff_approver_type is not None:
            new_prov["approver_type"] = eff_approver_type
        if eff_verdict_sha256 is not None:
            new_prov["judge_verdict_sha256"] = eff_verdict_sha256
        if is_cross_agent and source.agent_id is not None:
            new_prov["cross_agent_sod_verified"] = True
        src_specs_raw = source.provenance.get("specializations")
        src_specs = (
            [str(s).strip() for s in src_specs_raw if str(s).strip()]
            if isinstance(src_specs_raw, list | tuple)
            else []
        )
        extra_specs = (
            [str(s).strip() for s in specializations if str(s).strip()]
            if specializations is not None
            else []
        )
        merged_specs = list(dict.fromkeys([*src_specs, *extra_specs]))
        if merged_specs:
            new_prov["specializations"] = merged_specs

        vec: Sequence[float] | None = None
        emb_model = source.embedding_model
        emb_dims = source.embedding_dims
        if self._llm is not None:
            try:
                vecs = await self._llm.embed(texts=[vetted_summary])
                if vecs and len(vecs[0]) == 1536:
                    vec = vecs[0]
                    emb_dims = 1536
                    emb_model = next(
                        (
                            str(val).strip()
                            for attr in ("embed_model", "_embed_model", "_default_embed_model")
                            if isinstance((val := getattr(self._llm, attr, None)), str)
                            and val.strip()
                        ),
                        source.embedding_model,
                    )
            except Exception:  # noqa: BLE001  # reason: fallback to copying source embedding when LLM embed fails
                vec = None

        promoted_mem = Memory(
            content_raw=vetted_raw,
            summary=vetted_summary,
            type=source.type,
            embedding_model=emb_model,
            embedding_dims=emb_dims,
            provenance=new_prov,
            confidence=source.confidence,
            agent_id=source.agent_id,
            project_id=eff_project_id,
            domain_id=eff_domain_id,
            tenant_id=ctx.tenant_id,
            scope=target_scope,
            source_trust=source.source_trust,
        )
        promoted_id = await self._repo.upsert_memory(
            promoted_mem,
            embedding=vec,
            copy_embedding_from_id=memory_id if vec is None else None,
        )
        await bump_epoch(self._cache, ctx.tenant_id)
        result: dict[str, Any] = {
            "promoted_memory_id": promoted_id,
            "source_memory_id": memory_id,
            "target_scope": target_scope,
            "domain_id": eff_domain_id,
            "project_id": eff_project_id,
            "idempotent_replay": False,
        }
        if eff_approver_type is not None:
            result["approver_type"] = eff_approver_type
        if eff_verdict_sha256 is not None:
            result["judge_verdict_sha256"] = eff_verdict_sha256
        if is_cross_agent and source.agent_id is not None:
            result["cross_agent_sod_verified"] = True
        return result

    async def agent_brain_export(
        self,
        ctx: ActorContext,
        *,
        domain_id: str | None = None,
        brain_variant: str | None = None,
        specialization: str | None = None,
        min_confidence: float = 0.5,
        limit: int = MAX_K,
        redact_terms: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Export a sanitized portable Virtual Employee Brain Passport (L3 profile + L2 skills).

        Raw L1 episodes and tenant-specific L0/project data are never exported.
        All exported L2 skill summaries/content and L3 preferences are recursively
        scrubbed of PII, secrets, URLs, IPs, UUIDs, and source tenant/project identifiers,
        and sealed with a canonical SHA-256 integrity digest (passport_sha256).
        """
        await self._decide(
            ctx, "agent_brain_export", TargetScope(tenant_id=ctx.tenant_id, scope="agent")
        )
        eff_domain = await self._enforce_domain_boundary(ctx, "agent_brain_export", domain_id)
        profile = await self.agent_profile_get(ctx)
        max_k = max(1, min(limit, MAX_K))
        memories = await self._repo.get_memories(
            tenant_id=ctx.tenant_id,
            agent_id=ctx.agent_id,
            project_id=ctx.project_id,
            domain_id=eff_domain,
            k=max_k,
            scopes=("agent",),
            brain_variant=brain_variant,
            specialization=specialization,
            min_confidence=min_confidence,
        )
        norm_ctx_project = normalize_project_alias(ctx.project_id)
        base_terms = [
            ctx.tenant_id,
            ctx.project_id,
            *(
                [norm_ctx_project]
                if norm_ctx_project and norm_ctx_project != ctx.project_id
                else []
            ),
            ctx.agent_id,
            *([eff_domain] if eff_domain and eff_domain not in {"default"} else []),
            *redact_terms,
        ]
        skills: list[dict[str, Any]] = []
        total_redactions = 0
        for mem in memories:
            if mem.scope != "agent" or mem.confidence < min_confidence:
                continue
            if eff_domain is not None and mem.domain_id != eff_domain:
                continue
            norm_mem_project = normalize_project_alias(mem.project_id)
            mem_terms = [
                *base_terms,
                *([mem.project_id] if mem.project_id else []),
                *(
                    [norm_mem_project]
                    if norm_mem_project and norm_mem_project != mem.project_id
                    else []
                ),
                *([mem.agent_id] if mem.agent_id else []),
                *([mem.domain_id] if mem.domain_id else []),
            ]
            clean_summary, r_sum = sanitize_portable_text(mem.summary, redact_terms=mem_terms)
            clean_raw, r_raw = sanitize_portable_text(mem.content_raw, redact_terms=mem_terms)
            raw_bm = mem.provenance.get("brain_metadata")
            skill_bm: dict[str, Any] = (
                dict(raw_bm)
                if isinstance(raw_bm, Mapping)
                else {
                    "brain_variant": str(
                        mem.provenance.get("brain_variant") or (brain_variant or "default")
                    ),
                    "distiller_model": str(mem.provenance.get("distiller") or "reflect-v1"),
                    "embedding_model": mem.embedding_model,
                    "rag_params": {},
                }
            )
            clean_bm: dict[str, Any] = {}
            r_bm = 0
            for bm_k, bm_v in skill_bm.items():
                if bm_k in (
                    "brain_variant",
                    "distiller_model",
                    "embedding_model",
                    "extraction_model",
                ):
                    clean_bm[bm_k] = bm_v
                else:
                    c_val, c_cnt = sanitize_portable_value(bm_v, redact_terms=mem_terms)
                    clean_bm[bm_k] = c_val
                    r_bm += c_cnt
            raw_specs = mem.provenance.get("specializations")
            skill_specs = (
                [str(s).strip() for s in raw_specs if str(s).strip()]
                if isinstance(raw_specs, list | tuple)
                else []
            )
            clean_specs, r_sp = sanitize_portable_value(skill_specs, redact_terms=mem_terms)
            redactions = r_sum + r_raw + r_bm + r_sp
            total_redactions += redactions
            skills.append(
                {
                    "type": mem.type,
                    "domain_id": mem.domain_id or eff_domain,
                    "summary": clean_summary,
                    "content_raw": clean_raw,
                    "confidence": mem.confidence,
                    "brain_variant": str(
                        mem.provenance.get("brain_variant")
                        or clean_bm.get("brain_variant")
                        or (brain_variant or "default")
                    ),
                    "brain_metadata": clean_bm,
                    "specializations": clean_specs,
                    "redactions_applied": redactions,
                }
            )
        clean_display, r_disp = sanitize_portable_text(
            str(profile.display_name or ctx.agent_id), redact_terms=base_terms
        )
        total_redactions += r_disp
        clean_prefs, r_prefs = sanitize_portable_value(
            thaw_mapping(profile.standing_preferences) if profile.standing_preferences else {},
            redact_terms=base_terms,
        )
        total_redactions += r_prefs
        raw_bcfg = clean_prefs.get("brain_config") if isinstance(clean_prefs, Mapping) else {}
        bcfg = dict(raw_bcfg) if isinstance(raw_bcfg, Mapping) else {}
        passport_brain_metadata: dict[str, Any] = {
            "brain_variant": brain_variant or str(bcfg.get("active_brain_variant") or "default"),
            "distiller_model": str(bcfg.get("distiller_model") or "reflect-v1"),
            "extraction_model": str(bcfg.get("extraction_model") or "docling+litellm"),
            "embedding_model": str(bcfg.get("embedding_model") or "text-embedding-3-small"),
            "rag_params": dict(bcfg.get("rag_params") or {})
            if isinstance(bcfg.get("rag_params"), Mapping)
            else {},
        }
        agent_type_val = (
            clean_prefs.get("agent_type") or clean_prefs.get("role")
            if isinstance(clean_prefs, Mapping)
            else None
        )
        prof_specs_raw = (
            clean_prefs.get("specializations") if isinstance(clean_prefs, Mapping) else None
        )
        prof_specs = (
            [str(s) for s in prof_specs_raw if str(s).strip()]
            if isinstance(prof_specs_raw, list)
            else []
        )
        payload: dict[str, Any] = {
            "schema_version": "engramory.brain_passport.v1",
            "agent_id": ctx.agent_id,
            "agent_type": agent_type_val,
            "display_name": clean_display,
            "domain_id": eff_domain,
            "specializations": prof_specs,
            "brain_metadata": passport_brain_metadata,
            "standing_preferences": clean_prefs,
            "skills_exported": len(skills),
            "total_redactions": total_redactions,
            "skills": skills,
        }
        payload["passport_sha256"] = _compute_passport_sha256(payload)
        return payload

    async def agent_brain_import(
        self,
        ctx: ActorContext,
        *,
        passport: Mapping[str, Any],
        evidence_ref: str | None,
        target_domain_id: str | None = None,
        brain_variant: str | None = None,
        redact_terms: Sequence[str] = (),
        verify_integrity: bool = True,
        allow_type_override: bool = False,
    ) -> dict[str, Any]:
        """Governed import of a sanitized Virtual Employee Brain Passport into caller's tenant."""
        from engramory.core.models import Memory

        await self._decide(
            ctx, "agent_brain_import", TargetScope(tenant_id=ctx.tenant_id, scope="agent")
        )
        if not evidence_ref:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="agent_brain_import",
                allowed=False,
                reason="missing_evidence_ref",
            )
            raise GovernedWriteRejected("agent_brain_import requires evidence_ref")

        schema_ver = passport.get("schema_version")
        if schema_ver != "engramory.brain_passport.v1":
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="agent_brain_import",
                allowed=False,
                reason=f"unsupported_schema_version: {schema_ver}",
            )
            raise GovernedWriteRejected(
                f"Unsupported Brain Passport schema_version: {schema_ver!r}"
            )

        if not verify_integrity:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="agent_brain_import",
                allowed=False,
                reason="integrity_verification_required",
            )
            raise GovernedWriteRejected("agent_brain_import requires verify_integrity=True")

        supplied_sha = str(passport.get("passport_sha256") or "").strip()
        expected_sha = _compute_passport_sha256(passport)
        if not supplied_sha or supplied_sha != expected_sha:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="agent_brain_import",
                allowed=False,
                reason="passport_integrity_mismatch",
            )
            raise GovernedWriteRejected("Brain passport SHA-256 integrity check failed")

        if allow_type_override and "space" not in ctx.scopes:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="agent_brain_import",
                allowed=False,
                reason="type_override_requires_space_scope",
            )
            raise GovernedWriteRejected(
                "agent_brain_import allow_type_override requires space scope"
            )

        existing_profile = (
            await self._repo.get_agent_profile(ctx.agent_id, tenant_id=ctx.tenant_id)
            if hasattr(self._repo, "get_agent_profile")
            else None
        )
        if not isinstance(existing_profile, AgentProfile):
            existing_profile = None
        existing_prefs = (
            thaw_mapping(existing_profile.standing_preferences)
            if existing_profile is not None
            else {}
        )
        target_agent_type = (
            str(existing_prefs.get("agent_type") or existing_prefs.get("role") or "").strip()
            or None
        )
        raw_pass_prefs = passport.get("standing_preferences")
        pass_prefs_dict = (
            thaw_mapping(raw_pass_prefs) if isinstance(raw_pass_prefs, Mapping) else {}
        )
        passport_agent_type = (
            str(
                passport.get("agent_type")
                or pass_prefs_dict.get("agent_type")
                or pass_prefs_dict.get("role")
                or ""
            ).strip()
            or None
        )
        if (
            target_agent_type is not None
            and passport_agent_type is not None
            and target_agent_type != passport_agent_type
            and not allow_type_override
        ):
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="agent_brain_import",
                allowed=False,
                reason=(
                    f"agent_type_mismatch: target={target_agent_type} "
                    f"passport={passport_agent_type}"
                ),
            )
            raise GovernedWriteRejected(
                f"agent_type_mismatch: cannot import {passport_agent_type!r} brain "
                f"into {target_agent_type!r} instance without allow_type_override=True"
            )

        await self._enforce_domain_boundary(ctx, "agent_brain_import", target_domain_id)
        passport_dom = str(passport["domain_id"]).strip() if passport.get("domain_id") else None
        if target_domain_id is not None:
            eff_domain: str | None = target_domain_id
        elif ctx.domain_id is not None and "space" not in ctx.scopes:
            eff_domain = ctx.domain_id
        elif passport_dom and ("domain" in ctx.scopes or "space" in ctx.scopes):
            eff_domain = passport_dom
        else:
            eff_domain = ctx.domain_id
        clean_prefs, _ = sanitize_portable_value(pass_prefs_dict, redact_terms=redact_terms)
        prefs: dict[str, Any] = dict(existing_prefs)
        prefs.update(clean_prefs if isinstance(clean_prefs, Mapping) else {})
        if eff_domain:
            prefs["department_focus"] = eff_domain
        target_role = (
            str(existing_prefs.get("role") or existing_prefs.get("agent_type") or "").strip()
            or None
        )
        if target_agent_type:
            prefs["agent_type"] = target_agent_type
        elif passport_agent_type and "agent_type" not in prefs:
            prefs["agent_type"] = passport_agent_type
        if target_role:
            prefs["role"] = target_role
        elif target_agent_type:
            prefs["role"] = target_agent_type
        elif passport_agent_type and "role" not in prefs:
            prefs["role"] = passport_agent_type

        existing_specs_raw = existing_prefs.get("specializations")
        existing_specs = (
            [str(s).strip() for s in existing_specs_raw if str(s).strip()]
            if isinstance(existing_specs_raw, list | tuple)
            else []
        )
        imported_specs_raw = passport.get("specializations") or pass_prefs_dict.get(
            "specializations"
        )
        imported_specs = (
            [str(s).strip() for s in imported_specs_raw if str(s).strip()]
            if isinstance(imported_specs_raw, list | tuple)
            else []
        )
        clean_imp_specs, _ = sanitize_portable_value(imported_specs, redact_terms=redact_terms)
        merged_profile_specs = list(
            dict.fromkeys(
                [*existing_specs, *(clean_imp_specs if isinstance(clean_imp_specs, list) else [])]
            )
        )
        if merged_profile_specs:
            prefs["specializations"] = merged_profile_specs

        is_sibling_clone = bool(
            passport.get("agent_id") and str(passport.get("agent_id")) != ctx.agent_id
        )
        raw_display = (
            existing_profile.display_name
            if (is_sibling_clone and existing_profile is not None and existing_profile.display_name)
            else (
                passport.get("display_name")
                or (existing_profile.display_name if existing_profile else ctx.agent_id)
            )
        )
        clean_display, _ = sanitize_portable_text(
            str(raw_display or ctx.agent_id), redact_terms=redact_terms
        )

        passport_bm_raw = passport.get("brain_metadata")
        passport_bm, _ = sanitize_portable_value(
            dict(passport_bm_raw) if isinstance(passport_bm_raw, Mapping) else {},
            redact_terms=redact_terms,
        )

        # Screen profile + all skills BEFORE any DB write ([M2])
        vetted_skills: list[dict[str, Any]] = []
        try:
            vetted_display = inspect_memory_write(
                clean_display,
                tenant_id=ctx.tenant_id,
                writer_agent_id=ctx.agent_id,
                target="brain_import:display_name",
            )
            if prefs:
                inspect_memory_write(
                    json.dumps(prefs, sort_keys=True),
                    tenant_id=ctx.tenant_id,
                    writer_agent_id=ctx.agent_id,
                    target="brain_import:standing_preferences",
                )
            if passport_bm:
                inspect_memory_write(
                    json.dumps(passport_bm, sort_keys=True),
                    tenant_id=ctx.tenant_id,
                    writer_agent_id=ctx.agent_id,
                    target="brain_import:brain_metadata",
                )
            raw_skills = passport.get("skills") or []
            for idx, item in enumerate(raw_skills):
                if not isinstance(item, Mapping):
                    continue
                raw_sum = str(item.get("summary") or "").strip()
                raw_content = str(item.get("content_raw") or raw_sum).strip()
                if not raw_sum:
                    continue
                clean_sum, _ = sanitize_portable_text(raw_sum, redact_terms=redact_terms)
                clean_content, _ = sanitize_portable_text(raw_content, redact_terms=redact_terms)
                vetted_sum = inspect_memory_write(
                    clean_sum,
                    tenant_id=ctx.tenant_id,
                    writer_agent_id=ctx.agent_id,
                    target=f"brain_import:{idx}",
                )
                vetted_content = inspect_memory_write(
                    clean_content,
                    tenant_id=ctx.tenant_id,
                    writer_agent_id=ctx.agent_id,
                    target=f"brain_import:{idx}",
                )
                item_bm_raw = item.get("brain_metadata")
                item_bm, _ = sanitize_portable_value(
                    dict(item_bm_raw)
                    if isinstance(item_bm_raw, Mapping)
                    else dict(passport_bm if isinstance(passport_bm, Mapping) else {}),
                    redact_terms=redact_terms,
                )
                if item_bm:
                    inspect_memory_write(
                        json.dumps(item_bm, sort_keys=True),
                        tenant_id=ctx.tenant_id,
                        writer_agent_id=ctx.agent_id,
                        target=f"brain_import:{idx}:brain_metadata",
                    )
                item_specs_raw = item.get("specializations")
                item_specs = (
                    [str(s).strip() for s in item_specs_raw if str(s).strip()]
                    if isinstance(item_specs_raw, list | tuple)
                    else list(merged_profile_specs)
                )
                clean_item_specs, _ = sanitize_portable_value(item_specs, redact_terms=redact_terms)
                if clean_item_specs:
                    inspect_memory_write(
                        json.dumps(clean_item_specs, sort_keys=True),
                        tenant_id=ctx.tenant_id,
                        writer_agent_id=ctx.agent_id,
                        target=f"brain_import:{idx}:specializations",
                    )
                m_type = str(item.get("type") or "procedural")
                if m_type not in {"semantic", "episodic", "procedural"}:
                    m_type = "procedural"
                conf = max(0.0, min(1.0, float(item.get("confidence", 0.7))))
                eff_var = str(
                    brain_variant
                    or item.get("brain_variant")
                    or (item_bm.get("brain_variant") if isinstance(item_bm, Mapping) else None)
                    or (
                        passport_bm.get("brain_variant")
                        if isinstance(passport_bm, Mapping)
                        else None
                    )
                    or "default"
                )
                if isinstance(item_bm, dict):
                    item_bm["brain_variant"] = eff_var
                raw_item_dom = str(item.get("domain_id") or "").strip() or None
                if eff_domain is not None:
                    skill_dom: str | None = eff_domain
                elif (
                    raw_item_dom is not None
                    and ctx.domain_id is None
                    and ("domain" in ctx.scopes or "space" in ctx.scopes)
                ):
                    skill_dom = raw_item_dom
                else:
                    skill_dom = ctx.domain_id
                vetted_skills.append(
                    {
                        "summary": vetted_sum,
                        "content_raw": vetted_content,
                        "type": m_type,
                        "confidence": conf,
                        "domain_id": skill_dom,
                        "brain_variant": eff_var,
                        "brain_metadata": item_bm if isinstance(item_bm, Mapping) else {},
                        "specializations": clean_item_specs
                        if isinstance(clean_item_specs, list)
                        else [],
                    }
                )
        except MemoryPoisoningError as exc:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="agent_brain_import",
                allowed=False,
                reason=f"poisoning_rejected: {exc}",
            )
            raise GovernedWriteRejected(str(exc)) from exc

        imported_profile = AgentProfile(
            agent_id=ctx.agent_id,
            display_name=vetted_display,
            standing_preferences=prefs,
            tenant_id=ctx.tenant_id,
        )

        existing_memories = await self._repo.get_memories(
            tenant_id=ctx.tenant_id,
            agent_id=ctx.agent_id,
            project_id=ctx.project_id,
            domain_id=eff_domain,
            k=10000,
            scopes=("agent",),
        )
        existing_by_key: dict[tuple[str, str, str | None, str, str], str] = {}
        for em in existing_memories:
            if em.id is None:
                continue
            em_var = str(em.provenance.get("brain_variant") or "default")
            existing_by_key[(em_var, em.type, em.domain_id, em.summary, em.content_raw)] = em.id

        to_insert: list[dict[str, Any]] = []
        seen_new_keys: set[tuple[str, str, str | None, str, str]] = set()
        existing_ids: list[str] = []
        for sk in vetted_skills:
            dedup_key = (
                sk["brain_variant"],
                sk["type"],
                sk["domain_id"],
                sk["summary"],
                sk["content_raw"],
            )
            if dedup_key in existing_by_key:
                existing_ids.append(existing_by_key[dedup_key])
            elif dedup_key not in seen_new_keys:
                seen_new_keys.add(dedup_key)
                to_insert.append(sk)

        embeddings: Sequence[Sequence[float]] | None = None
        embed_model_name = "none/portable-passport"
        if self._llm is not None and to_insert:
            try:
                embeddings = await self._llm.embed(texts=[s["summary"] for s in to_insert])
                embed_model_name = next(
                    (
                        val
                        for attr in ("embed_model", "_embed_model", "_default_embed_model")
                        if isinstance((val := getattr(self._llm, attr, None)), str) and val.strip()
                    ),
                    "text-embedding-3-small",
                )
            except Exception:  # noqa: BLE001  # reason: degraded LLM endpoint must not block canonical passport import
                embeddings = None

        mem_pairs: list[tuple[Memory, Sequence[float] | None]] = []
        for idx, sk in enumerate(to_insert):
            vec_cand = (
                embeddings[idx]
                if (
                    embeddings is not None
                    and idx < len(embeddings)
                    and len(embeddings[idx]) == 1536
                )
                else None
            )
            eff_emb_model = (
                embed_model_name
                if vec_cand is not None
                else str(sk["brain_metadata"].get("embedding_model") or "none/portable-passport")
            )
            prov: dict[str, Any] = {
                "source": "portable_brain_passport",
                "evidence_ref": evidence_ref,
                "source_agent_id": str(passport.get("agent_id") or "specialist"),
                "brain_variant": sk["brain_variant"],
                "brain_metadata": dict(sk["brain_metadata"]),
            }
            if passport_agent_type or target_agent_type:
                prov["agent_type"] = target_agent_type or passport_agent_type
            if sk["specializations"]:
                prov["specializations"] = list(sk["specializations"])
            mem = Memory(
                content_raw=sk["content_raw"],
                summary=sk["summary"],
                type=sk["type"],
                embedding_model=eff_emb_model,
                embedding_dims=1536 if vec_cand is not None else None,
                provenance=prov,
                agent_id=ctx.agent_id,
                project_id=None,
                domain_id=sk["domain_id"],
                tenant_id=ctx.tenant_id,
                scope="agent",
                confidence=sk["confidence"],
            )
            mem_pairs.append((mem, vec_cand))

        if isinstance(self._repo, Repository):
            inserted_ids = await self._repo.import_agent_brain(
                tenant_id=ctx.tenant_id,
                profile=imported_profile,
                memories=mem_pairs,
            )
        else:
            if hasattr(self._repo, "upsert_agent_profile"):
                await self._repo.upsert_agent_profile(imported_profile)
            inserted_ids = []
            for mem, vec_cand in mem_pairs:
                mid = await self._repo.upsert_memory(mem, embedding=vec_cand)
                inserted_ids.append(mid)
        memory_ids = [*existing_ids, *inserted_ids]
        if self._cache is not None:
            await self._cache.delete(key=profile_key(ctx.tenant_id, ctx.agent_id))
        await bump_epoch(self._cache, ctx.tenant_id)

        return {
            "agent_id": ctx.agent_id,
            "agent_type": target_agent_type or passport_agent_type,
            "tenant_id": ctx.tenant_id,
            "domain_id": eff_domain,
            "specializations": merged_profile_specs,
            "skills_imported": len(memory_ids),
            "memory_ids": memory_ids,
        }

    async def agent_brain_compare(
        self,
        ctx: ActorContext,
        *,
        variant_a: str,
        variant_b: str,
        query: str | None = None,
        k: int = 5,
        scope: str = "agent",
        domain_id: str | None = None,
        specialization: str | None = None,
    ) -> dict[str, Any]:
        """Compare two multi-model brain variants (variant_a vs. variant_b) across
        skill statistics, retrieval feedback useful_rate, and optional live query hits."""
        await self._decide(
            ctx, "agent_brain_compare", TargetScope(tenant_id=ctx.tenant_id, scope=scope)
        )
        eff_domain = await self._enforce_domain_boundary(ctx, "agent_brain_compare", domain_id)
        metrics_a = await self._repo.get_brain_variant_metrics(
            tenant_id=ctx.tenant_id,
            variant=variant_a,
            scope=scope,
            agent_id=ctx.agent_id if scope == "agent" else None,
            project_id=ctx.project_id if scope == "project" else None,
            domain_id=eff_domain,
            specialization=specialization,
        )
        metrics_b = await self._repo.get_brain_variant_metrics(
            tenant_id=ctx.tenant_id,
            variant=variant_b,
            scope=scope,
            agent_id=ctx.agent_id if scope == "agent" else None,
            project_id=ctx.project_id if scope == "project" else None,
            domain_id=eff_domain,
            specialization=specialization,
        )
        score_a = (metrics_a["useful_rate"] * 0.6) + (metrics_a["mean_confidence"] * 0.4)
        score_b = (metrics_b["useful_rate"] * 0.6) + (metrics_b["mean_confidence"] * 0.4)
        if abs(score_a - score_b) < 1e-6:
            winner = (
                variant_a if metrics_a["skill_count"] >= metrics_b["skill_count"] else variant_b
            )
        else:
            winner = variant_a if score_a > score_b else variant_b

        result: dict[str, Any] = {
            "agent_id": ctx.agent_id,
            "tenant_id": ctx.tenant_id,
            "scope": scope,
            "domain_id": eff_domain,
            "specialization": specialization,
            "variant_a": metrics_a,
            "variant_b": metrics_b,
            "winner": winner,
        }
        if query and query.strip():
            levels = _granted_levels(scope, ctx.scopes)
            max_hits = max(1, min(k, MAX_K))
            query_vec: Sequence[float] | None = None
            if self._llm is not None:
                try:
                    vecs = await self._llm.embed(texts=[query])
                    if vecs and len(vecs[0]) == 1536:
                        query_vec = vecs[0]
                except Exception:  # noqa: BLE001  # reason: compare falls back to lexical/recency retrieval
                    query_vec = None
            mems_a = await self._repo.get_memories(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                domain_id=eff_domain,
                k=max_hits,
                query=query,
                query_vec=query_vec,
                scopes=levels,
                brain_variant=variant_a,
                specialization=specialization,
            )
            mems_b = await self._repo.get_memories(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                domain_id=eff_domain,
                k=max_hits,
                query=query,
                query_vec=query_vec,
                scopes=levels,
                brain_variant=variant_b,
                specialization=specialization,
            )
            summaries_a = {m.summary for m in mems_a}
            summaries_b = {m.summary for m in mems_b}
            union_cnt = len(summaries_a | summaries_b)
            overlap_ratio = (
                round(len(summaries_a & summaries_b) / union_cnt, 4) if union_cnt > 0 else 0.0
            )
            result["query_comparison"] = {
                "query": query,
                "variant_a_hits": [
                    {"memory_id": m.id, "summary": m.summary, "score": m.confidence} for m in mems_a
                ],
                "variant_b_hits": [
                    {"memory_id": m.id, "summary": m.summary, "score": m.confidence} for m in mems_b
                ],
                "overlap_ratio": overlap_ratio,
            }
        return result

    async def agent_space_offboard(
        self,
        ctx: ActorContext,
        *,
        evidence_ref: str | None,
        target_agent_id: str | None = None,
        reason: str = "cross_tenant_reassignment",
        purge_episodes: bool = True,
        retire_memories: bool = True,
    ) -> dict[str, Any]:
        """Governed transactional offboarding of a Virtual Employee's private
        scope='agent' space on the caller's tenant."""
        offboard_agent = target_agent_id or ctx.agent_id
        req_scope = "space" if offboard_agent != ctx.agent_id else "agent"
        await self._decide(
            ctx,
            "agent_space_offboard",
            TargetScope(tenant_id=ctx.tenant_id, scope=req_scope),
            note=reason,
        )
        if not evidence_ref:
            await self.audit_denial(ctx, "agent_space_offboard", "missing_evidence_ref")
            raise GovernedWriteRejected("agent_space_offboard requires evidence_ref")

        counts = await self._repo.offboard_agent_space(
            tenant_id=ctx.tenant_id,
            agent_id=offboard_agent,
            reason=reason,
            purge_episodes=purge_episodes,
            retire_memories=retire_memories,
        )
        await purge_agent_l1(
            self._cache,
            tenant_id=ctx.tenant_id,
            agent_id=offboard_agent,
            project_id=ctx.project_id,
        )
        if self._cache is not None:
            await self._cache.delete(key=profile_key(ctx.tenant_id, offboard_agent))
        await bump_epoch(self._cache, ctx.tenant_id)
        return {
            "agent_id": offboard_agent,
            "tenant_id": ctx.tenant_id,
            "reason": reason,
            "evidence_ref": evidence_ref,
            **counts,
        }

    async def memory_ingest_event(
        self,
        ctx: ActorContext,
        event_data: Mapping[str, Any] | Any,
        *,
        scope: str = "project",
    ) -> dict[str, Any]:
        """Validate, screen, and persist a structured ExperienceEvent into L1 episodes."""
        from engramory.core.experience import ExperienceEvent

        await self._decide(
            ctx, "memory_ingest_event", TargetScope(tenant_id=ctx.tenant_id, scope=scope)
        )
        if isinstance(event_data, ExperienceEvent):
            ev = event_data
        else:
            raw_ev = dict(event_data)
            if not raw_ev.get("tenant_id"):
                raw_ev["tenant_id"] = ctx.tenant_id
            if not raw_ev.get("project") and ctx.project_id:
                raw_ev["project"] = ctx.project_id
            if not raw_ev.get("producer") and ctx.agent_id:
                raw_ev["producer"] = ctx.agent_id
            ev = ExperienceEvent.from_dict(raw_ev)
        if ev.tenant_id != ctx.tenant_id:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="memory_ingest_event",
                allowed=False,
                reason=f"cross_tenant_event_rejected: {ev.tenant_id}",
            )
            raise AuthzError("out_of_scope")
        if (
            ctx.project_id is not None
            and ev.project != ctx.project_id
            and "space" not in ctx.scopes
        ):
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="memory_ingest_event",
                allowed=False,
                reason=f"cross_project_event_rejected: {ev.project}",
            )
            raise AuthzError("out_of_scope")
        if ev.producer != ctx.agent_id and "space" not in ctx.scopes:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="memory_ingest_event",
                allowed=False,
                reason=f"cross_agent_event_rejected: {ev.producer}",
            )
            raise AuthzError("out_of_scope")
        await self._enforce_domain_boundary(ctx, "memory_ingest_event", ev.domain_id)
        try:
            ep = ev.to_episode(
                scope=scope,
                verified_space_scope=(scope == "space" and "space" in ctx.scopes),
            )
        except MemoryPoisoningError as exc:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="memory_ingest_event",
                allowed=False,
                reason=f"poisoning_rejected: {exc}",
            )
            raise GovernedWriteRejected(str(exc)) from exc
        ep_id = await self._repo.add_episode(ep)
        raw_session = ev.payload.get("session_id") if isinstance(ev.payload, Mapping) else None
        ev_session = str(raw_session).strip() if raw_session else None
        await push_l1_episode(self._cache, episode_id=ep_id, episode=ep, session_id=ev_session)
        await publish_reflect_wake(
            self._events,
            tenant_id=ctx.tenant_id,
            agent_id=ep.agent_id,
            episode_id=ep_id,
            project_id=ep.project_id,
            kind=ev.kind,
        )
        await bump_epoch(self._cache, ctx.tenant_id)
        return {
            "episode_id": ep_id,
            "event_id": ev.event_id,
            "kind": ev.kind,
            "project": ev.project,
            "producer": ev.producer,
            "tenant_id": ev.tenant_id,
        }

    async def memory_learning_health(
        self,
        ctx: ActorContext,
        *,
        project_id: str | None = None,
        limit: int = 500,
        scope: str = "project",
    ) -> dict[str, Any]:
        """Compute closed-loop learning health metrics over recent episodes for caller's tenant."""
        await self._decide(
            ctx, "memory_learning_health", TargetScope(tenant_id=ctx.tenant_id, scope=scope)
        )
        if (
            project_id is not None
            and ctx.project_id is not None
            and project_id != ctx.project_id
            and "space" not in ctx.scopes
        ):
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="memory_learning_health",
                allowed=False,
                reason=f"cross_project_health_rejected: {project_id}",
            )
            raise AuthzError("out_of_scope")
        eff_proj = project_id if project_id is not None else ctx.project_id
        health_kwargs: dict[str, Any] = {
            "tenant_id": ctx.tenant_id,
            "project_id": eff_proj,
            "limit": limit,
        }
        if scope == "agent":
            health_kwargs["agent_id"] = ctx.agent_id
        summary = await self._repo.get_learning_health_summary(**health_kwargs)
        return {
            "tenant_id": ctx.tenant_id,
            "project_id": eff_proj,
            **summary,
        }

    async def knowledge_ingest(
        self,
        ctx: ActorContext,
        *,
        doc_id: str,
        citation: str,
        text: str,
        evidence_ref: str | None,
        scope: str = "project",
        version: int = 1,
        modality: str = "text",
        blob_sha256: str | None = None,
        blob_uri: str | None = None,
        media_metadata: Mapping[str, Any] | None = None,
    ) -> str:
        """Governed write: authorize first, then require an approved-evidence
        reference (ADR-06). Both gates audit their decision."""
        await self._decide(
            ctx, "knowledge_ingest", TargetScope(tenant_id=ctx.tenant_id, scope=scope)
        )
        if not evidence_ref:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="knowledge_ingest",
                allowed=False,
                reason="missing_evidence_ref",
            )
            raise GovernedWriteRejected("knowledge_ingest requires evidence_ref")
        try:
            vetted_text = inspect_memory_write(
                text,
                tenant_id=ctx.tenant_id,
                writer_agent_id=ctx.agent_id,
                target=doc_id,
            )
            if media_metadata:
                _validate_metadata_size(media_metadata, "media_metadata")
                inspect_memory_write(
                    json.dumps(thaw_mapping(media_metadata), sort_keys=True),
                    tenant_id=ctx.tenant_id,
                    writer_agent_id=ctx.agent_id,
                    target=doc_id,
                )
        except MemoryPoisoningError as exc:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="knowledge_ingest",
                allowed=False,
                reason=f"poisoning_rejected: {exc}",
            )
            raise GovernedWriteRejected(str(exc)) from exc
        eff_domain = await self._enforce_domain_boundary(ctx, "knowledge_ingest", None)
        section = KBSection(
            doc_id=doc_id,
            citation=citation,
            text=vetted_text,
            project_id=None if scope in ("domain", "space") else ctx.project_id,
            domain_id=eff_domain if scope == "domain" else None,
            tenant_id=ctx.tenant_id,
            scope=scope,
            agent_id=ctx.agent_id,
            version=version,
            modality=modality,
            blob_sha256=blob_sha256,
            blob_uri=blob_uri,
            media_metadata=media_metadata or {},
        )
        try:
            sec_id = await self._repo.upsert_kb_section(section)
            await bump_epoch(self._cache, ctx.tenant_id)
            return sec_id
        except ValidationError as exc:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="knowledge_ingest",
                allowed=False,
                reason=f"cross_project_collision: {exc}",
            )
            raise GovernedWriteRejected(str(exc)) from exc

    async def knowledge_ingest_batch(
        self,
        ctx: ActorContext,
        *,
        sections: Sequence[KBSection],
        evidence_ref: str | None,
        scope: str = "project",
    ) -> list[str]:
        """Governed batch write: authorize first, then require an approved-evidence
        reference (ADR-06). Both gates audit their decision."""
        await self._decide(
            ctx, "knowledge_ingest", TargetScope(tenant_id=ctx.tenant_id, scope=scope)
        )
        if not evidence_ref:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="knowledge_ingest",
                allowed=False,
                reason="missing_evidence_ref",
            )
            raise GovernedWriteRejected("knowledge_ingest requires evidence_ref")

        vetted_sections: list[KBSection] = []
        for s in sections:
            # Bound scope and domain_id to authorized scope / caller's department boundary
            target_scope = s.scope if s.scope in ctx.scopes else scope
            eff_sec_dom = await self._enforce_domain_boundary(ctx, "knowledge_ingest", s.domain_id)
            try:
                vetted_text = inspect_memory_write(
                    s.text,
                    tenant_id=ctx.tenant_id,
                    writer_agent_id=ctx.agent_id,
                    target=s.doc_id,
                )
                if s.media_metadata:
                    _validate_metadata_size(s.media_metadata, "media_metadata")
                    inspect_memory_write(
                        json.dumps(thaw_mapping(s.media_metadata), sort_keys=True),
                        tenant_id=ctx.tenant_id,
                        writer_agent_id=ctx.agent_id,
                        target=s.doc_id,
                    )
            except MemoryPoisoningError as exc:
                await self._repo.record_audit(
                    tenant_id=ctx.tenant_id,
                    agent_id=ctx.agent_id,
                    project_id=ctx.project_id,
                    action="knowledge_ingest",
                    allowed=False,
                    reason=f"poisoning_rejected: {exc}",
                )
                raise GovernedWriteRejected(str(exc)) from exc

            vetted_sections.append(
                KBSection(
                    doc_id=s.doc_id,
                    citation=s.citation,
                    text=vetted_text,
                    project_id=None if target_scope in ("domain", "space") else ctx.project_id,
                    tenant_id=ctx.tenant_id,
                    domain_id=eff_sec_dom,
                    scope=target_scope,
                    agent_id=ctx.agent_id,
                    version=s.version,
                    modality=s.modality,
                    blob_sha256=s.blob_sha256,
                    blob_uri=s.blob_uri,
                    media_metadata=s.media_metadata,
                )
            )

        try:
            res = await self._repo.upsert_kb_sections_batch(vetted_sections)
        except ValidationError as exc:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="knowledge_ingest",
                allowed=False,
                reason=f"cross_project_collision: {exc}",
            )
            raise GovernedWriteRejected(str(exc)) from exc
        if isinstance(res, dict):
            ids = list(res.values())
        else:
            ids = list(res)

        if self._llm is not None and vetted_sections and ids:
            try:
                embeddings = await self._llm.embed(texts=[s.text for s in vetted_sections])
                model_name = next(
                    (
                        val
                        for attr in ("embed_model", "_embed_model", "_default_embed_model")
                        if isinstance((val := getattr(self._llm, attr, None)), str) and val.strip()
                    ),
                    "text-embedding-3-small",
                )
                updates = [
                    (sec_id, vec)
                    for sec_id, vec in zip(ids, embeddings, strict=False)
                    if vec and len(vec) == 1536
                ]
                if updates and hasattr(self._repo, "set_kb_sections_embedding_batch"):
                    await self._repo.set_kb_sections_embedding_batch(
                        updates,
                        tenant_id=ctx.tenant_id,
                        embedding_model=model_name,
                    )
            except Exception as exc:  # noqa: BLE001  # reason: offline/degraded LLM must not fail canonical section ingestion
                logger.debug("Skipping section embedding in knowledge_ingest_batch: %s", exc)

        await bump_epoch(self._cache, ctx.tenant_id)
        return ids

    async def knowledge_search(
        self,
        ctx: ActorContext,
        query: str,
        *,
        domain_id: str | None = None,
        query_vec: Sequence[float] | None = None,
        scope: str | None = None,
        modality: str | None = None,
        expand_graph: bool = False,
        graph_depth: int = 1,
        limit: int = 5,
    ) -> list[KBSection]:
        """Search knowledge sections with tenant/project scoping, modality filter, and GraphRAG."""
        eff_scope = scope or "project"
        await self._decide(
            ctx, "knowledge_search", TargetScope(tenant_id=ctx.tenant_id, scope=eff_scope)
        )
        eff_domain_id = await self._enforce_domain_boundary(ctx, "knowledge_search", domain_id)
        max_limit = max(1, min(limit, MAX_K))
        safe_depth = max(1, min(graph_depth, 6))
        epoch = await get_or_init_epoch(self._cache, ctx.tenant_id)
        l0_ck = (
            l0_kb_key(
                tenant_id=ctx.tenant_id,
                epoch=epoch,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                domain_id=eff_domain_id,
                scope=scope,
                allowed_scopes=sorted(ctx.scopes),
                modality=modality,
                expand_graph=expand_graph,
                graph_depth=safe_depth,
                limit=max_limit,
                query=query,
            )
            if query_vec is None and epoch is not None and self._cache is not None
            else None
        )
        if l0_ck is not None and self._cache is not None:
            cached_kb = deserialize_kb_sections(await self._cache.get(key=l0_ck))
            if cached_kb is not None:
                get_telemetry().record_counter("engramory.cache.hits", 1.0, {"tier": "l0"})
                return cached_kb
            get_telemetry().record_counter("engramory.cache.misses", 1.0, {"tier": "l0"})

        eff_vec = query_vec
        if eff_vec is None:
            eff_vec = await self._embed_query_cached(query)

        search_kwargs: dict[str, Any] = {
            "tenant_id": ctx.tenant_id,
            "project_id": ctx.project_id,
            "domain_id": eff_domain_id,
            "agent_id": ctx.agent_id,
            "query_vec": eff_vec,
            "scope": scope,
            "allowed_scopes": sorted(ctx.scopes),
            "limit": max_limit,
        }
        if modality is not None:
            search_kwargs["modality"] = modality
        results = await self._repo.search_kb_sections(query, **search_kwargs)
        if not expand_graph or not results:
            if l0_ck is not None and self._cache is not None:
                await self._cache.set(
                    key=l0_ck,
                    value=serialize_kb_sections(results),
                    ttl_seconds=SEARCH_TTL_SECONDS,
                )
            return results

        eff_project_id = ctx.project_id if eff_scope in ("agent", "project") else None
        enriched: list[KBSection] = []
        for sec in results:
            seed_ids: list[str] = [sec.doc_id]
            if "#" in sec.citation:
                anchor = sec.citation.split("#", 1)[1]
                seed_ids.append(f"{sec.doc_id}#{anchor}")
            if sec.blob_sha256:
                seed_ids.append(f"blob:{sec.blob_sha256[:16]}")

            neighbors_by_id: dict[str, Mapping[str, Any]] = {}
            for seed_id in seed_ids:
                hits = await self._expand_neighbors_with_fallback(
                    id=seed_id,
                    tenant_id=ctx.tenant_id,
                    depth=safe_depth,
                    project_id=eff_project_id,
                    domain_id=eff_domain_id,
                    allowed_scopes=sorted(ctx.scopes),
                )
                for hit in hits:
                    nid = str(hit.get("id", ""))
                    if nid and nid not in neighbors_by_id:
                        neighbors_by_id[nid] = dict(hit)

            if neighbors_by_id:
                new_meta = {
                    **thaw_mapping(sec.media_metadata),
                    "graph_context": list(neighbors_by_id.values()),
                }
                enriched.append(dataclasses.replace(sec, media_metadata=new_meta))
            else:
                enriched.append(sec)
        if l0_ck is not None and self._cache is not None:
            await self._cache.set(
                key=l0_ck,
                value=serialize_kb_sections(enriched),
                ttl_seconds=SEARCH_TTL_SECONDS,
            )
        return enriched

    async def blob_put(
        self,
        ctx: ActorContext,
        *,
        file_path: Path | str | None = None,
        key: str | None = None,
        data: bytes | None = None,
        content_type: str = "application/octet-stream",
        scope: str = "project",
        metadata: Mapping[str, Any] | None = None,
        allowed_root: Path | None = None,
        enforce_project_boundary: bool = False,
    ) -> dict[str, Any]:
        """Governed write of a raw binary blob into the CAS storage adapter (PLAN-023)."""
        from engramory.core.docs_tools import resolve_confined_repo_path

        await self._decide(ctx, "blob_put", TargetScope(tenant_id=ctx.tenant_id, scope=scope))
        if self._storage is None:
            raise RuntimeError("StoragePort adapter is not configured on AccessSurface")

        if metadata:
            _validate_metadata_size(metadata, "blob metadata")
            try:
                inspect_memory_write(
                    json.dumps(thaw_mapping(metadata), sort_keys=True),
                    tenant_id=ctx.tenant_id,
                    writer_agent_id=ctx.agent_id,
                    target=key or str(file_path or "blob"),
                )
            except MemoryPoisoningError as exc:
                await self._repo.record_audit(
                    tenant_id=ctx.tenant_id,
                    agent_id=ctx.agent_id,
                    project_id=ctx.project_id,
                    action="blob_put",
                    allowed=False,
                    reason=f"poisoning_rejected: {exc}",
                )
                raise GovernedWriteRejected(str(exc)) from exc

        if file_path is not None:
            raw_p = Path(file_path)
            if raw_p.is_symlink():
                raise ValidationError(f"Symlink paths are rejected for blob_put: {file_path}")
            confined_p = resolve_confined_repo_path(
                raw_p,
                allowed_root=allowed_root,
                project_id=ctx.project_id,
                enforce_project_boundary=enforce_project_boundary,
            )
            blob = await self._storage.put_file(
                file_path=confined_p,
                content_type=content_type,
                tenant_id=ctx.tenant_id,
                project_id=ctx.project_id,
                metadata=metadata,
            )
        elif data is not None:
            await self._storage.put(
                key=key or "",
                data=data,
                content_type=content_type,
                tenant_id=ctx.tenant_id,
                project_id=ctx.project_id,
                metadata=metadata,
            )
            import hashlib as _hashlib

            sha = _hashlib.sha256(data).hexdigest()
            head_res = await self._storage.head(key=sha, tenant_id=ctx.tenant_id)
            if head_res is None:
                raise RuntimeError("Blob put succeeded but head lookup returned None")
            blob = head_res
        else:
            raise ValidationError("blob_put requires either file_path or data")

        return {
            "sha256": blob.sha256,
            "tenant_id": blob.tenant_id,
            "project_id": blob.project_id,
            "media_type": blob.media_type,
            "byte_size": blob.byte_size,
            "chunk_size_bytes": blob.chunk_size_bytes,
            "chunk_count": blob.chunk_count,
            "storage_tier": blob.storage_tier,
            "status": blob.status,
            "blob_uri": f"pgblob://{blob.tenant_id}/{blob.sha256}",
        }

    async def blob_head(
        self,
        ctx: ActorContext,
        *,
        sha256: str,
        scope: str = "project",
    ) -> dict[str, Any] | None:
        """Governed metadata lookup of a CAS blob by SHA-256 within caller's tenant/project."""
        await self._decide(ctx, "blob_head", TargetScope(tenant_id=ctx.tenant_id, scope=scope))
        if self._storage is None:
            return None
        eff_proj = None if (scope == "space" and "space" in ctx.scopes) else ctx.project_id
        blob = await self._storage.head(key=sha256, tenant_id=ctx.tenant_id, project_id=eff_proj)
        if blob is None:
            return None
        return {
            "sha256": blob.sha256,
            "tenant_id": blob.tenant_id,
            "project_id": blob.project_id,
            "media_type": blob.media_type,
            "byte_size": blob.byte_size,
            "chunk_size_bytes": blob.chunk_size_bytes,
            "chunk_count": blob.chunk_count,
            "storage_tier": blob.storage_tier,
            "status": blob.status,
            "blob_uri": f"pgblob://{blob.tenant_id}/{blob.sha256}",
            "metadata": thaw_mapping(blob.metadata),
        }

    async def blob_get(
        self,
        ctx: ActorContext,
        *,
        sha256: str,
        scope: str = "project",
        max_bytes: int = MAX_SURFACE_BLOB_BYTES,
    ) -> bytes:
        """Governed read of a bounded CAS blob by SHA-256 within caller's tenant/project."""
        await self._decide(ctx, "blob_get", TargetScope(tenant_id=ctx.tenant_id, scope=scope))
        if self._storage is None:
            raise RuntimeError("StoragePort adapter is not configured on AccessSurface")
        eff_proj = None if (scope == "space" and "space" in ctx.scopes) else ctx.project_id
        bounded_max = max(1, min(int(max_bytes), 64 * 1024 * 1024))
        return await self._storage.get(
            key=sha256,
            tenant_id=ctx.tenant_id,
            project_id=eff_proj,
            max_bytes=bounded_max,
        )

    async def knowledge_ingest_files(
        self,
        ctx: ActorContext,
        *,
        paths: Sequence[Path | str],
        evidence_ref: str | None,
        scope: str = "project",
        domain_id: str | None = None,
        embed: bool = True,
        project_graph: bool = True,
        docling: bool = False,
        repo_root: Path | None = None,
        enforce_project_boundary: bool = False,
    ) -> dict[str, list[str]]:
        """Governed batch file ingestion into kb_sections + CAS + optional graph."""
        from engramory.core.docs_tools import has_symlink_component, resolve_confined_repo_path
        from engramory.core.extraction.router import SmartExtractionRouter
        from engramory.core.knowledge import KnowledgeCore

        await self._decide(
            ctx,
            "knowledge_ingest",
            TargetScope(tenant_id=ctx.tenant_id, scope=scope),
        )
        if not evidence_ref:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="knowledge_ingest",
                allowed=False,
                reason="missing_evidence_ref",
            )
            raise GovernedWriteRejected("knowledge_ingest requires evidence_ref")
        eff_domain = await self._enforce_domain_boundary(ctx, "knowledge_ingest", domain_id)
        confined_root = (
            resolve_confined_repo_path(
                repo_root,
                project_id=ctx.project_id,
                enforce_project_boundary=enforce_project_boundary,
            )
            if repo_root is not None
            else None
        )
        confined_paths: list[Path] = []
        for p in paths:
            raw_p = Path(p)
            if has_symlink_component(raw_p, confined_root):
                raise ValidationError(f"Symlink paths are rejected for knowledge_ingest: {raw_p}")
            confined_paths.append(
                resolve_confined_repo_path(
                    raw_p,
                    allowed_root=confined_root,
                    project_id=ctx.project_id,
                    enforce_project_boundary=enforce_project_boundary,
                )
            )
        router = SmartExtractionRouter(enable_docling=docling)
        core = KnowledgeCore(
            self._repo,
            llm=self._llm,
            storage=self._storage,
            graph=self._graph,
            router=router,
        )
        try:
            ingest_res = await core.ingest_documents_batch(
                confined_paths,
                tenant_id=ctx.tenant_id,
                project_id=ctx.project_id,
                domain_id=eff_domain,
                scope=scope,
                agent_id=ctx.agent_id,
                evidence_ref=evidence_ref,
                embed=embed,
                project_graph=project_graph,
                ingest_runbooks=False,
                repo_root=confined_root,
            )
            await bump_epoch(self._cache, ctx.tenant_id)
            return ingest_res
        except MemoryPoisoningError as exc:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="knowledge_ingest",
                allowed=False,
                reason=f"poisoning_rejected: {exc}",
            )
            raise GovernedWriteRejected(str(exc)) from exc
        except ValidationError as exc:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="knowledge_ingest",
                allowed=False,
                reason=f"validation_rejected: {exc}",
            )
            raise GovernedWriteRejected(str(exc)) from exc

    async def knowledge_sync_git(
        self,
        ctx: ActorContext,
        *,
        repo_path: Path | str,
        base_sha: str | None = None,
        head_sha: str | None = None,
        scope: str = "project",
        enforce_project_boundary: bool = False,
    ) -> dict[str, Any]:
        """Governed commit-differential git repository sync into L0 knowledge base."""
        from engramory.core.docs_tools import has_symlink_component, resolve_confined_repo_path
        from engramory.core.git_sync import GitSyncEngine

        await self._decide(
            ctx,
            "knowledge_sync_git",
            TargetScope(tenant_id=ctx.tenant_id, scope=scope),
        )
        await self._enforce_domain_boundary(ctx, "knowledge_sync_git", None)
        raw_root = Path(repo_path)
        if has_symlink_component(raw_root):
            raise ValidationError(f"Symlink repo path rejected: {repo_path}")
        confined_root = resolve_confined_repo_path(
            raw_root,
            project_id=ctx.project_id,
            enforce_project_boundary=enforce_project_boundary,
        )
        engine = GitSyncEngine()
        eff_proj = None if scope in ("domain", "space") else ctx.project_id
        sync_res = await engine.sync(
            self._repo,
            repo_path=confined_root,
            base_sha=base_sha,
            head_sha=head_sha,
            tenant_id=ctx.tenant_id,
            project_id=eff_proj,
            scope=scope,
            llm=self._llm,
            storage=self._storage,
            graph=self._graph,
        )
        await bump_epoch(self._cache, ctx.tenant_id)
        return {
            "success": sync_res.success,
            "base_sha": sync_res.base_sha,
            "head_sha": sync_res.head_sha,
            "files_added": sync_res.files_added,
            "files_modified": sync_res.files_modified,
            "files_deleted": sync_res.files_deleted,
            "files_skipped": sync_res.files_skipped,
            "sections_created": sync_res.sections_created,
            "duration_ms": sync_res.duration_ms,
        }

    async def sdd_ingest(
        self,
        ctx: ActorContext,
        *,
        sdd_root: Path | str,
        evidence_ref: str | None,
        project_id: str | None = None,
        scope: str = "project",
        reconcile: bool = True,
        ingest_fn: Any = None,
        enforce_project_boundary: bool = False,
    ) -> dict[str, Any]:
        """Governed ingestion of SDD multi-layer DAG into canonical Postgres + Neo4j."""
        from engramory.core.docs_tools import has_symlink_component, resolve_confined_repo_path
        from engramory.core.kb_graph import ingest_sdd_knowledge_graph, resolve_sdd_project_id

        await self._decide(
            ctx,
            "sdd_ingest",
            TargetScope(tenant_id=ctx.tenant_id, scope=scope),
        )
        clean_ref = str(evidence_ref or "").strip()
        if not clean_ref:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="sdd_ingest",
                allowed=False,
                reason="missing_evidence_ref",
            )
            raise GovernedWriteRejected("sdd_ingest requires evidence_ref")
        if project_id is not None and project_id != ctx.project_id and "space" not in ctx.scopes:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="sdd_ingest",
                allowed=False,
                reason=f"cross_project_sdd_ingest_rejected: {project_id}",
            )
            raise AuthzError("out_of_scope: cross-project sdd_ingest denied")

        raw_root = Path(sdd_root)
        if has_symlink_component(raw_root):
            raise ValidationError(f"Symlink sdd_root rejected: {sdd_root}")
        confined_sdd = resolve_confined_repo_path(
            raw_root,
            project_id=ctx.project_id,
            enforce_project_boundary=enforce_project_boundary,
        )
        eff_proj = resolve_sdd_project_id(
            confined_sdd,
            explicit_id=project_id,
            config_id=ctx.project_id,
        )
        if eff_proj != ctx.project_id and "space" not in ctx.scopes:
            eff_proj = ctx.project_id
        if ingest_fn is not None:
            num_ent, num_rel = await ingest_fn(
                sdd_root=str(confined_sdd),
                tenant_id=ctx.tenant_id,
                project_id=eff_proj,
                reconcile=reconcile,
            )
        else:
            num_ent, num_rel = await ingest_sdd_knowledge_graph(
                self._repo,
                self._graph,
                sdd_root=confined_sdd,
                tenant_id=ctx.tenant_id,
                project_id=eff_proj,
                reconcile=reconcile,
            )
        await bump_epoch(self._cache, ctx.tenant_id)
        return {
            "status": "ok",
            "sdd_root": str(confined_sdd),
            "tenant_id": ctx.tenant_id,
            "project_id": eff_proj,
            "evidence_ref": clean_ref,
            "reconcile": reconcile,
            "entities_ingested": num_ent,
            "relations_ingested": num_rel,
        }

    async def knowledge_ingest_media(
        self,
        ctx: ActorContext,
        *,
        file_path: Path | str,
        evidence_ref: str | None,
        scope: str = "project",
        domain_id: str | None = None,
        embed: bool = True,
        project_graph: bool = True,
        allowed_root: Path | None = None,
        enforce_project_boundary: bool = False,
    ) -> dict[str, Any]:
        """Governed multimodal ingestion (CAS blob + derived sections + dual-engine graph)."""
        from engramory.core.docs_tools import has_symlink_component, resolve_confined_repo_path
        from engramory.core.knowledge import KnowledgeCore

        await self._decide(
            ctx,
            "knowledge_ingest_media",
            TargetScope(tenant_id=ctx.tenant_id, scope=scope),
        )
        eff_domain = await self._enforce_domain_boundary(ctx, "knowledge_ingest_media", domain_id)
        if not evidence_ref:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="knowledge_ingest_media",
                allowed=False,
                reason="missing_evidence_ref",
            )
            raise GovernedWriteRejected("knowledge_ingest_media requires evidence_ref")

        raw_p = Path(file_path)
        if has_symlink_component(raw_p, allowed_root):
            raise ValidationError(
                f"Symlink paths are rejected for knowledge_ingest_media: {file_path}"
            )
        confined_p = resolve_confined_repo_path(
            raw_p,
            allowed_root=allowed_root,
            project_id=ctx.project_id,
            enforce_project_boundary=enforce_project_boundary,
        )
        core = KnowledgeCore(
            self._repo,
            llm=self._llm,
            storage=self._storage,
            graph=self._graph,
        )
        try:
            media_res = await core.ingest_media_file(
                confined_p,
                tenant_id=ctx.tenant_id,
                project_id=ctx.project_id,
                domain_id=eff_domain,
                scope=scope,
                agent_id=ctx.agent_id,
                evidence_ref=evidence_ref,
                embed=embed,
                project_graph=project_graph,
                repo_root=allowed_root,
            )
            await bump_epoch(self._cache, ctx.tenant_id)
            return media_res
        except MemoryPoisoningError as exc:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="knowledge_ingest_media",
                allowed=False,
                reason=f"poisoning_rejected: {exc}",
            )
            raise GovernedWriteRejected(str(exc)) from exc
        except ValidationError as exc:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="knowledge_ingest_media",
                allowed=False,
                reason=f"validation_rejected: {exc}",
            )
            raise GovernedWriteRejected(str(exc)) from exc

    async def docs_ingest_runbook(
        self,
        ctx: ActorContext,
        *,
        doc: KBDocument,
        steps: Sequence[KBRunbookStep],
        evidence_ref: str | None,
        scope: str = "project",
        _preauthorized: bool = False,
    ) -> dict[str, Any]:
        """Governed write of L0 kb_documents and kb_runbook_steps (ADR-06)."""
        if not _preauthorized:
            await self._decide(
                ctx, "docs_ingest_runbook", TargetScope(tenant_id=ctx.tenant_id, scope=scope)
            )
        else:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="docs_ingest_runbook",
                allowed=True,
                reason=f"allowed: preauthorized scope {scope!r}",
            )
        if not evidence_ref:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="docs_ingest_runbook",
                allowed=False,
                reason="missing_evidence_ref",
            )
            raise GovernedWriteRejected("docs_ingest_runbook requires evidence_ref")

        try:
            vetted_title = inspect_memory_write(
                doc.title,
                tenant_id=ctx.tenant_id,
                writer_agent_id=ctx.agent_id,
                target=doc.doc_id,
            )
            if doc.frontmatter:
                inspect_memory_write(
                    json.dumps(thaw_mapping(doc.frontmatter), sort_keys=True, default=str),
                    tenant_id=ctx.tenant_id,
                    writer_agent_id=ctx.agent_id,
                    target=doc.doc_id,
                )
        except MemoryPoisoningError as exc:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="docs_ingest_runbook",
                allowed=False,
                reason=f"poisoning_rejected: {exc}",
            )
            raise GovernedWriteRejected(str(exc)) from exc

        vetted_steps: list[KBRunbookStep] = []
        for st in steps:
            try:
                vetted_heading = inspect_memory_write(
                    st.heading_path,
                    tenant_id=ctx.tenant_id,
                    writer_agent_id=ctx.agent_id,
                    target=doc.doc_id,
                )
                vetted_prose = (
                    inspect_memory_write(
                        st.prose_context,
                        tenant_id=ctx.tenant_id,
                        writer_agent_id=ctx.agent_id,
                        target=doc.doc_id,
                    )
                    if st.prose_context
                    else ""
                )
                vetted_cmd = inspect_memory_write(
                    st.command_body,
                    tenant_id=ctx.tenant_id,
                    writer_agent_id=ctx.agent_id,
                    target=doc.doc_id,
                )
            except MemoryPoisoningError as exc:
                await self._repo.record_audit(
                    tenant_id=ctx.tenant_id,
                    agent_id=ctx.agent_id,
                    project_id=ctx.project_id,
                    action="docs_ingest_runbook",
                    allowed=False,
                    reason=f"poisoning_rejected: {exc}",
                )
                raise GovernedWriteRejected(str(exc)) from exc
            vetted_steps.append(
                KBRunbookStep(
                    step_uid=st.step_uid,
                    doc_id=doc.doc_id,
                    step_order=st.step_order,
                    step_id=st.step_id,
                    heading_path=vetted_heading,
                    tier=st.tier,
                    mode=st.mode,
                    command_body=vetted_cmd,
                    prose_context=vetted_prose,
                    expect_exit=st.expect_exit,
                    timeout_sec=st.timeout_sec,
                    rollback_step=st.rollback_step,
                    tenant_id=ctx.tenant_id,
                )
            )

        eff_scope = scope if scope in ctx.scopes else "project"
        if "space" not in ctx.scopes:
            eff_doc_dom = await self._enforce_domain_boundary(
                ctx, "docs_ingest_runbook", doc.domain_id
            )
        else:
            eff_doc_dom = doc.domain_id
        locked_doc = KBDocument(
            doc_id=doc.doc_id,
            repo_path=doc.repo_path,
            title=vetted_title,
            kind=doc.kind,
            namespace=doc.namespace,
            status=doc.status,
            autonomy_tier=doc.autonomy_tier,
            frontmatter=doc.frontmatter,
            watched_paths=doc.watched_paths,
            trigger_alerts=doc.trigger_alerts,
            last_verified=doc.last_verified,
            review_ttl_days=doc.review_ttl_days,
            git_commit_sha=evidence_ref,
            project_id=None if eff_scope in ("domain", "space") else ctx.project_id,
            domain_id=eff_doc_dom,
            tenant_id=ctx.tenant_id,
            scope=eff_scope,
            agent_id=ctx.agent_id,
        )
        try:
            await self._repo.upsert_kb_document(locked_doc)
        except ValidationError as exc:
            await self._repo.record_audit(
                tenant_id=ctx.tenant_id,
                agent_id=ctx.agent_id,
                project_id=ctx.project_id,
                action="docs_ingest_runbook",
                allowed=False,
                reason=f"cross_project_collision: {exc}",
            )
            raise GovernedWriteRejected(str(exc)) from exc
        step_count = await self._repo.upsert_kb_runbook_steps(
            ctx.tenant_id, locked_doc.doc_id, vetted_steps
        )
        await bump_epoch(self._cache, ctx.tenant_id)
        return {
            "status": "ok",
            "doc_id": locked_doc.doc_id,
            "step_count": step_count,
        }

    async def docs_slice_runbook(
        self,
        ctx: ActorContext,
        *,
        doc_id: str | None = None,
        alert_id: str | None = None,
        max_tier: str | None = None,
        scope: str = "project",
        domain_id: str | None = None,
        include_memories: bool = True,
        token_budget: int = DEFAULT_TOKEN_BUDGET,
        format: str = "json",
    ) -> dict[str, Any]:
        """Governed read of L0 runbook steps + optional L2 distilled memories."""
        from engramory.core.docs_tools import format_runbook_slice

        await self._decide(
            ctx, "docs_slice_runbook", TargetScope(tenant_id=ctx.tenant_id, scope=scope)
        )
        eff_slice_dom = await self._enforce_domain_boundary(ctx, "docs_slice_runbook", domain_id)
        l0_steps = await self._repo.slice_runbook(
            tenant_id=ctx.tenant_id,
            project_id=ctx.project_id,
            domain_id=eff_slice_dom,
            agent_id=ctx.agent_id,
            scope=scope,
            allowed_scopes=sorted(ctx.scopes),
            doc_id=doc_id,
            alert_id=alert_id,
            max_tier=max_tier,
        )
        eff_token_budget = max(1, min(int(token_budget), MAX_TOKEN_BUDGET))
        l2_memories: list[dict[str, Any]] = []
        if include_memories and (alert_id or doc_id):
            query_str = alert_id or doc_id or "runbook"
            try:
                hits = await self.memory_search(
                    ctx,
                    query_str,
                    scope=scope,
                    k=4,
                    token_budget=max(250, eff_token_budget // 4),
                )
                l2_memories = [
                    {
                        "id": h.memory_id,
                        "content": h.summary,
                        "score": h.score,
                        "token_count": h.token_count,
                    }
                    for h in hits
                ]
            except StoreUnavailable:
                raise
            except Exception:
                l2_memories = []

        return format_runbook_slice(
            l0_steps,
            memories=l2_memories,
            token_budget=eff_token_budget,
            output_format=format,
        )
