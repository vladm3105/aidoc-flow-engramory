"""Three-tier fail-open Valkey memory cache helpers (SPEC-03 / SPEC-06).

Strictly stdlib + ``engramory.ports`` / ``engramory.core.models`` only
(`test_no_vendor_imports.py`). Never imports ``redis`` directly.

Key layout:
- ``eng:l1:{h}``       — Tier 1 L1 working-memory ring buffer (LPUSH/LTRIM cap 100, TTL 7200s)
- ``eng:l1:sess:{h}``  — Tier 1 session-specific L1 buffer (TTL 7200s)
- ``eng:l1:sessidx:{h}`` — Set of L1 + session keys per (tenant, agent) for O(1) offboard purge
- ``eng:emb:{h}``      — Tier 2 raw float32[1536] query embedding cache (6144 bytes, TTL 21600s)
- ``eng:epoch:{h}``    — Per-tenant nonce-initialized monotonic invalidation epoch (TTL 86400s)
- ``eng:l2s:{h}``      — Tier 3 epoch-keyed L2 memory retrieval cache (TTL 120s)
- ``eng:l0k:{h}``      — Tier 3 epoch-keyed L0 knowledge search cache (TTL 120s)
- ``eng:prof:{h}``     — Tier 3 L3 agent profile cache (TTL 300s)
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import secrets
import struct
import time
from collections import deque
from collections.abc import Mapping, MutableMapping, Sequence
from typing import Any

from engramory.core.models import AgentProfile, Episode, KBSection, thaw_mapping, thaw_value
from engramory.ports.cache import CachePort
from engramory.ports.events import EventsPort

logger = logging.getLogger(__name__)

EMBEDDING_DIMS = 1536
_EMBED_STRUCT = struct.Struct(f"<{EMBEDDING_DIMS}f")
EMBED_TTL_SECONDS = 21600
L1_MAX_ITEMS = 100
L1_TTL_SECONDS = 7200
EPOCH_TTL_SECONDS = 86400
SEARCH_TTL_SECONDS = 120
PROFILE_TTL_SECONDS = 300
REFLECT_LEASE_TTL_SECONDS = 120
DISTILL_COOLDOWN_SECONDS = 60

_NATS_TOKEN_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _hash_parts(*parts: str) -> str:
    """Collision-free SHA-256 hex digest using 4-byte length-prefixed parts."""
    h = hashlib.sha256()
    for part in parts:
        raw = part.encode("utf-8", errors="replace")
        h.update(len(raw).to_bytes(4, "big"))
        h.update(raw)
    return h.hexdigest()


def normalize_query_text(query: str) -> str:
    return " ".join(query.strip().lower().split())


def l1_key(tenant_id: str, agent_id: str, project_id: str | None) -> str:
    return f"eng:l1:{_hash_parts('l1', tenant_id, agent_id, project_id or '')}"


def l1_sess_key(tenant_id: str, agent_id: str, session_id: str) -> str:
    return f"eng:l1:sess:{_hash_parts('l1sess', tenant_id, agent_id, session_id)}"


def l1_sessidx_key(tenant_id: str, agent_id: str) -> str:
    return f"eng:l1:sessidx:{_hash_parts('l1idx', tenant_id, agent_id)}"


def emb_key(model: str, dims: int, query: str) -> str:
    return f"eng:emb:{_hash_parts('emb', model, str(dims), normalize_query_text(query))}"


def epoch_key(tenant_id: str) -> str:
    return f"eng:epoch:{_hash_parts('epoch', tenant_id)}"


def profile_key(tenant_id: str, agent_id: str) -> str:
    return f"eng:prof:{_hash_parts('prof', tenant_id, agent_id)}"


def l2_search_key(
    *,
    tenant_id: str,
    epoch: str,
    agent_id: str,
    project_id: str | None,
    domain_id: str | None,
    scopes: Sequence[str],
    brain_variant: str | None,
    specialization: str | None,
    memory_types: Sequence[str] | None,
    k: int,
    token_budget: int | None,
    expand_graph: bool,
    query: str,
) -> str:
    return "eng:l2s:" + _hash_parts(
        "l2s",
        tenant_id,
        epoch,
        agent_id,
        project_id or "",
        domain_id or "",
        ",".join(sorted(scopes)),
        brain_variant or "",
        specialization or "",
        ",".join(sorted(memory_types)) if memory_types is not None else "*",
        str(k),
        "none" if token_budget is None else str(token_budget),
        "1" if expand_graph else "0",
        normalize_query_text(query),
    )


def l0_kb_key(
    *,
    tenant_id: str,
    epoch: str,
    agent_id: str,
    project_id: str | None,
    domain_id: str | None,
    scope: str | None,
    allowed_scopes: Sequence[str],
    modality: str | None,
    expand_graph: bool,
    graph_depth: int,
    limit: int,
    query: str,
) -> str:
    return "eng:l0k:" + _hash_parts(
        "l0k",
        tenant_id,
        epoch,
        agent_id,
        project_id or "",
        domain_id or "",
        scope or "",
        ",".join(sorted(allowed_scopes)),
        modality or "",
        "1" if expand_graph else "0",
        str(graph_depth),
        str(limit),
        normalize_query_text(query),
    )


def pack_embedding_f32(vec: Sequence[float]) -> bytes | None:
    if len(vec) != EMBEDDING_DIMS:
        return None
    try:
        return _EMBED_STRUCT.pack(*(float(x) for x in vec))
    except (TypeError, ValueError, struct.error):
        return None


def unpack_embedding_f32(raw: bytes | None) -> list[float] | None:
    if raw is None or len(raw) != _EMBED_STRUCT.size:
        return None
    try:
        return list(_EMBED_STRUCT.unpack(raw))
    except struct.error:
        return None


def _new_epoch_seed() -> bytes:
    """Non-zero strictly increasing millisecond+CSPRNG seed valid for Redis INCR."""
    ms = time.time_ns() // 1_000_000
    seed_val = (ms * 1_000_000) + secrets.randbelow(1_000_000)
    if seed_val <= 0:
        seed_val = secrets.randbelow(900_000) + 100_000
    return str(seed_val).encode("ascii")


async def get_or_init_epoch(cache: CachePort | None, tenant_id: str) -> str | None:
    """Return current non-zero numeric tenant epoch, or None on cache loss (never '0')."""
    if cache is None:
        return None
    ek = epoch_key(tenant_id)
    try:
        seed = _new_epoch_seed()
        raw = await cache.get(key=ek)
        if raw is not None:
            decoded = raw.decode("ascii", errors="ignore").strip()
            if decoded.isdigit() and decoded != "0":
                return decoded
            await cache.set(key=ek, value=seed, ttl_seconds=EPOCH_TTL_SECONDS)
            return seed.decode("ascii")
        if await cache.set_nx(key=ek, value=seed, ttl_seconds=EPOCH_TTL_SECONDS):
            return seed.decode("ascii")
        raw2 = await cache.get(key=ek)
        if raw2 is not None:
            decoded2 = raw2.decode("ascii", errors="ignore").strip()
            if decoded2.isdigit() and decoded2 != "0":
                return decoded2
            await cache.set(key=ek, value=seed, ttl_seconds=EPOCH_TTL_SECONDS)
            return seed.decode("ascii")
    except Exception as exc:  # noqa: BLE001  # reason: cache failures must degrade fail-open to DB reads
        logger.debug("Epoch lookup bypassed (fail-open): %s", exc)
    return None


async def bump_epoch(cache: CachePort | None, tenant_id: str) -> None:
    """Atomically advance or initialize tenant cache epoch on any mutation."""
    if cache is None:
        return
    ek = epoch_key(tenant_id)
    try:
        seed = _new_epoch_seed()
        if not await cache.set_nx(key=ek, value=seed, ttl_seconds=EPOCH_TTL_SECONDS):
            new_val = await cache.incr(key=ek)
            if new_val > 0:
                await cache.expire(key=ek, ttl_seconds=EPOCH_TTL_SECONDS)
    except Exception as exc:  # noqa: BLE001  # reason: cache invalidation failure must never block mutations
        logger.debug("Epoch bump ignored (fail-open): %s", exc)


def sanitize_nats_token(raw: str) -> str:
    cleaned = _NATS_TOKEN_RE.sub("_", raw.strip()).strip("_")
    return (cleaned or "default")[:48]


async def publish_reflect_wake(
    events: EventsPort | None,
    *,
    tenant_id: str,
    agent_id: str,
    episode_id: str,
    project_id: str | None = None,
    kind: str = "note",
) -> None:
    """Publish a sanitized best-effort wake signal to JetStream/NATS for worker pickup."""
    if events is None:
        return
    subject = (
        f"engramory.reflect.wake.{sanitize_nats_token(tenant_id)}.{sanitize_nats_token(agent_id)}"
    )
    payload = {
        "episode_id": episode_id,
        "tenant_id": tenant_id,
        "agent_id": agent_id,
        "project_id": project_id,
        "kind": kind,
        "ts": time.time(),
    }
    try:
        await events.publish(topic=subject, event=payload)
    except Exception as exc:  # noqa: BLE001  # reason: wake signal is purely opportunistic; periodic poll still runs
        logger.debug("Reflect wake publish failed (ignored): %s", exc)


def episode_to_l1_record(
    *,
    episode_id: str,
    episode: Episode,
    session_id: str | None = None,
) -> dict[str, Any]:
    meta = thaw_mapping(episode.metadata)
    specs_raw = meta.get("specializations")
    specs: list[str] = (
        [str(s).strip() for s in specs_raw if str(s).strip()]
        if isinstance(specs_raw, list | tuple)
        else []
    )
    eff_session = session_id or (str(meta.get("session_id") or "").strip() or None)
    return {
        "episode_id": episode_id,
        "tenant_id": episode.tenant_id,
        "agent_id": episode.agent_id,
        "project_id": episode.project_id,
        "domain_id": episode.domain_id,
        "kind": episode.kind,
        "content": episode.content_raw,
        "scope": str(meta.get("scope") or "agent"),
        "brain_variant": (str(meta.get("brain_variant") or "").strip() or None),
        "specializations": specs,
        "session_id": eff_session,
        "ts": time.time(),
    }


async def push_l1_episode(
    cache: CachePort | None,
    *,
    episode_id: str,
    episode: Episode,
    session_id: str | None = None,
) -> None:
    """Write-through newly appended episode to L1 buffer & track key in sessidx."""
    if cache is None:
        return
    rec = episode_to_l1_record(episode_id=episode_id, episode=episode, session_id=session_id)
    raw = json.dumps(rec, sort_keys=True, separators=(",", ":")).encode("utf-8")
    main_k = l1_key(episode.tenant_id, episode.agent_id, episode.project_id)
    idx_k = l1_sessidx_key(episode.tenant_id, episode.agent_id)
    tracked: list[str] = [main_k]
    try:
        await cache.lpush_capped(
            key=main_k,
            value=raw,
            max_len=L1_MAX_ITEMS,
            ttl_seconds=L1_TTL_SECONDS,
        )
        eff_sess = rec.get("session_id")
        if eff_sess:
            sk = l1_sess_key(episode.tenant_id, episode.agent_id, str(eff_sess))
            tracked.append(sk)
            await cache.lpush_capped(
                key=sk,
                value=raw,
                max_len=L1_MAX_ITEMS,
                ttl_seconds=L1_TTL_SECONDS,
            )
        await cache.sadd(key=idx_k, members=tracked, ttl_seconds=L1_TTL_SECONDS)
    except Exception as exc:  # noqa: BLE001  # reason: L1 write-through must fail open when Valkey is down
        logger.debug("L1 push bypassed (fail-open): %s", exc)


async def read_l1_episodes(
    cache: CachePort | None,
    *,
    tenant_id: str,
    agent_id: str,
    project_id: str | None,
    session_id: str | None = None,
    limit: int = L1_MAX_ITEMS,
) -> list[dict[str, Any]]:
    if cache is None or limit <= 0:
        return []
    target_k = (
        l1_sess_key(tenant_id, agent_id, session_id)
        if session_id
        else l1_key(tenant_id, agent_id, project_id)
    )
    try:
        raw_items = await cache.lrange(key=target_k, start=0, stop=limit - 1)
    except Exception:  # noqa: BLE001  # reason: L1 read fails open to PG fallback
        return []
    out: list[dict[str, Any]] = []
    for item in raw_items:
        try:
            decoded = json.loads(item.decode("utf-8"))
            if isinstance(decoded, dict):
                out.append(decoded)
        except Exception as exc:  # noqa: BLE001  # reason: skip corrupted cache items fail-open
            logger.debug("Skipping corrupted L1 cache item: %s", exc)
            continue
    return out


async def purge_agent_l1(
    cache: CachePort | None,
    *,
    tenant_id: str,
    agent_id: str,
    project_id: str | None = None,
) -> int:
    """Evict L1 buffer & session keys for an agent without SCAN via sessidx."""
    if cache is None:
        return 0
    idx_k = l1_sessidx_key(tenant_id, agent_id)
    try:
        keys_to_delete: list[str] = list(await cache.smembers(key=idx_k))
        if project_id is not None:
            keys_to_delete.append(l1_key(tenant_id, agent_id, project_id))
        keys_to_delete.append(idx_k)
        return await cache.delete_many(keys=keys_to_delete)
    except Exception as exc:  # noqa: BLE001  # reason: purge failure must never block offboard or reflect
        logger.debug("L1 purge ignored (fail-open): %s", exc)
        return 0


def filter_l1_records(
    records: Sequence[Mapping[str, Any]],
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
) -> list[tuple[dict[str, Any], float]]:
    """Enforce strict isolation predicates and lexical+recency score on L1 records."""
    scope_set = set(allowed_scopes)
    eff_variant = brain_variant.strip() if brain_variant and brain_variant.strip() else None
    eff_spec = specialization.strip() if specialization and specialization.strip() else None
    terms = [t for t in normalize_query_text(query).split() if len(t) >= 2]
    results: list[tuple[dict[str, Any], float]] = []
    seen_ids: set[str] = set()
    now_ts = time.time()
    for raw in records:
        ep_id = str(raw.get("episode_id") or "")
        if not ep_id or ep_id in exclude_episode_ids or ep_id in seen_ids:
            continue
        if str(raw.get("tenant_id") or "") != tenant_id:
            continue
        if str(raw.get("agent_id") or "") != agent_id:
            continue
        if project_id is not None and raw.get("project_id") != project_id:
            continue
        if domain_id is not None and raw.get("domain_id") != domain_id:
            continue
        rec_scope = str(raw.get("scope") or "agent")
        if rec_scope not in scope_set:
            continue
        if session_id is not None and raw.get("session_id") != session_id:
            continue
        if eff_variant is not None and raw.get("brain_variant") != eff_variant:
            continue
        if eff_spec is not None:
            specs = raw.get("specializations")
            if not isinstance(specs, list | tuple) or eff_spec not in specs:
                continue
        seen_ids.add(ep_id)
        content_lower = str(raw.get("content") or "").lower()
        lexical_hits = sum(1 for t in terms if t in content_lower)
        lexical_score = (lexical_hits / len(terms)) if terms else 0.0
        raw_ts = raw.get("ts")
        try:
            item_ts = float(raw_ts) if raw_ts is not None else now_ts
        except (TypeError, ValueError):
            item_ts = now_ts
        age_sec = max(0.0, now_ts - item_ts)
        recency = 1.0 / (1.0 + (age_sec / 3600.0))
        score = round(0.4 + (0.4 * lexical_score) + (0.2 * recency), 6)
        results.append((dict(raw), score))

    def _sort_key(item: tuple[dict[str, Any], float]) -> tuple[float, float]:
        raw_item_ts = item[0].get("ts")
        try:
            ts_val = float(raw_item_ts) if raw_item_ts is not None else 0.0
        except (TypeError, ValueError):
            ts_val = 0.0
        return (item[1], ts_val)

    results.sort(key=_sort_key, reverse=True)
    return results


def serialize_kept_rows(kept: Sequence[tuple[Any, ...]]) -> bytes:
    """Serialize AccessSurface kept L2 tuples to compact JSON bytes."""
    rows = [[thaw_value(col) for col in row] for row in kept]
    return json.dumps(rows, separators=(",", ":")).encode("utf-8")


def deserialize_kept_rows(
    raw: bytes | None,
) -> list[tuple[str, str, float, dict[str, Any], int, str, float, float]] | None:
    if not raw:
        return None
    try:
        decoded = json.loads(raw.decode("utf-8"))
        if not isinstance(decoded, list):
            return None
        out: list[tuple[str, str, float, dict[str, Any], int, str, float, float]] = []
        for item in decoded:
            if not isinstance(item, list) or len(item) != 8:
                return None
            out.append(
                (
                    str(item[0]),
                    str(item[1]),
                    float(item[2]),
                    dict(item[3]) if isinstance(item[3], dict) else {},
                    int(item[4]),
                    str(item[5]),
                    float(item[6]),
                    float(item[7]),
                )
            )
        return out
    except Exception:  # noqa: BLE001  # reason: malformed cached payload must degrade to cache miss
        return None


def serialize_kb_sections(sections: Sequence[KBSection]) -> bytes:
    rows = []
    for sec in sections:
        rows.append(
            {
                "id": sec.id,
                "doc_id": sec.doc_id,
                "citation": sec.citation,
                "text": sec.text,
                "scope": sec.scope,
                "tenant_id": sec.tenant_id,
                "project_id": sec.project_id,
                "domain_id": sec.domain_id,
                "version": sec.version,
                "modality": sec.modality,
                "blob_sha256": sec.blob_sha256,
                "blob_uri": sec.blob_uri,
                "media_metadata": thaw_mapping(sec.media_metadata),
            }
        )
    return json.dumps(rows, separators=(",", ":")).encode("utf-8")


def deserialize_kb_sections(raw: bytes | None) -> list[KBSection] | None:
    if not raw:
        return None
    try:
        decoded = json.loads(raw.decode("utf-8"))
        if not isinstance(decoded, list):
            return None
        return [
            KBSection(
                id=str(item["id"]),
                doc_id=str(item["doc_id"]),
                citation=str(item["citation"]),
                text=str(item["text"]),
                scope=str(item["scope"]),
                tenant_id=str(item["tenant_id"]),
                project_id=item.get("project_id"),
                domain_id=item.get("domain_id"),
                version=int(item.get("version", 1)),
                modality=str(item.get("modality", "text")),
                blob_sha256=item.get("blob_sha256"),
                blob_uri=item.get("blob_uri"),
                media_metadata=item.get("media_metadata") or {},
            )
            for item in decoded
        ]
    except Exception:  # noqa: BLE001  # reason: malformed cached KB payload degrades to cache miss
        return None


def serialize_profile(profile: AgentProfile) -> bytes:
    payload = {
        "agent_id": profile.agent_id,
        "tenant_id": profile.tenant_id,
        "display_name": profile.display_name,
        "standing_preferences": thaw_mapping(profile.standing_preferences),
    }
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def deserialize_profile(raw: bytes | None) -> AgentProfile | None:
    if not raw:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            return None
        disp = data.get("display_name")
        return AgentProfile(
            agent_id=str(data["agent_id"]),
            tenant_id=str(data["tenant_id"]),
            display_name=str(disp) if disp is not None else None,
            standing_preferences=data.get("standing_preferences") or {},
        )
    except Exception:  # noqa: BLE001  # reason: malformed cached profile degrades to cache miss
        return None


def reflect_lock_key(tenant_id: str, agent_id: str) -> str:
    return f"eng:lock:reflect:{_hash_parts('reflect_lock', tenant_id, agent_id)}"


def distill_cooldown_key(tenant_id: str, agent_id: str) -> str:
    return f"eng:cd:distill:{_hash_parts('distill_cd', tenant_id, agent_id)}"


async def acquire_reflect_lease(
    cache: CachePort | None,
    *,
    tenant_id: str,
    agent_id: str,
    owner_id: str,
    ttl_seconds: int = REFLECT_LEASE_TTL_SECONDS,
) -> bool | None:
    """Acquire a short-TTL Valkey lease; returns None when cache is absent or unavailable."""
    if cache is None:
        return None
    lk = reflect_lock_key(tenant_id, agent_id)
    try:
        acquired = await cache.set_nx(
            key=lk,
            value=owner_id.encode("utf-8"),
            ttl_seconds=max(1, int(ttl_seconds)),
        )
        if acquired:
            return True
        holder = await cache.get(key=lk)
        if holder is not None and holder.decode("utf-8", errors="ignore") == owner_id:
            await cache.expire(key=lk, ttl_seconds=max(1, int(ttl_seconds)))
            return True
        return False
    except Exception as exc:  # noqa: BLE001  # reason: fail over to PostgreSQL distillation_leases on cache loss
        logger.debug("Valkey reflect lease unavailable, falling back to DB lease: %s", exc)
        return None


async def release_reflect_lease(
    cache: CachePort | None,
    *,
    tenant_id: str,
    agent_id: str,
    owner_id: str,
) -> None:
    """Release a Valkey reflect lease only if still held by ``owner_id``."""
    if cache is None:
        return
    lk = reflect_lock_key(tenant_id, agent_id)
    try:
        holder = await cache.get(key=lk)
        if holder is not None and holder.decode("utf-8", errors="ignore") == owner_id:
            await cache.delete(key=lk)
    except Exception as exc:  # noqa: BLE001  # reason: lease release failure expires via short TTL
        logger.debug("Valkey reflect lease release ignored: %s", exc)


async def check_distill_cooldown(
    cache: CachePort | None,
    *,
    tenant_id: str,
    agent_id: str,
    cooldown_seconds: int = DISTILL_COOLDOWN_SECONDS,
) -> bool | None:
    """Return True if cooldown gate passed, False if rate-limited, None if cache unavailable."""
    if cache is None or cooldown_seconds <= 0:
        return None if cache is None else True
    ck = distill_cooldown_key(tenant_id, agent_id)
    try:
        return await cache.set_nx(
            key=ck,
            value=b"1",
            ttl_seconds=max(1, int(cooldown_seconds)),
        )
    except Exception as exc:  # noqa: BLE001  # reason: degrade to in-process cooldown on cache loss
        logger.debug("Valkey distill cooldown unavailable: %s", exc)
        return None


def sse_channel_key(session_id: str) -> str:
    """Return Valkey Pub/Sub channel key for cross-replica MCP SSE relay."""
    return f"eng:sse:{session_id}"


def sse_meta_key(session_id: str) -> str:
    """Return Valkey ownership metadata key for an active MCP SSE session."""
    return f"eng:sse:meta:{session_id}"


def rate_limit_key(*, tenant_id: str, agent_id: str, action_group: str) -> str:
    """Return scoped Valkey sliding-window rate-limit key under ``eng:`` namespace."""
    return f"eng:rl:{_hash_parts('rl', tenant_id, agent_id, action_group)}"


async def check_rate_limit(
    cache: CachePort | None,
    *,
    tenant_id: str,
    agent_id: str,
    action_group: str,
    limit: int,
    window_seconds: int = 60,
    local_windows: MutableMapping[str, deque[float]] | None = None,
) -> tuple[bool, int, int]:
    """Check sliding-window quota returning ``(allowed, remaining, retry_after_sec)``."""
    safe_limit = max(1, int(limit))
    safe_window = max(1, int(window_seconds))
    rk = rate_limit_key(tenant_id=tenant_id, agent_id=agent_id, action_group=action_group)
    sw_fn = getattr(cache, "sliding_window_allow", None) if cache is not None else None
    if callable(sw_fn):
        now_ms = int(time.time() * 1000)
        member = f"{now_ms}:{secrets.token_hex(6)}"
        try:
            res = await sw_fn(
                key=rk,
                now_ms=now_ms,
                window_ms=safe_window * 1000,
                limit=safe_limit,
                member=member,
            )
            if isinstance(res, tuple) and len(res) == 3:
                return bool(res[0]), int(res[1]), int(res[2])
        except Exception as exc:  # noqa: BLE001  # reason: sliding-window rate limiter fails open on cache outage
            logger.debug("Cache rate limiter error (failing open): %s", exc)
            return True, safe_limit, 0

    if local_windows is None:
        return True, safe_limit, 0

    now = time.monotonic()
    cutoff = now - float(safe_window)
    bucket = local_windows.get(rk)
    if bucket is None:
        if len(local_windows) >= 4096:
            expired_keys = [
                k for k, dq in list(local_windows.items()) if not dq or dq[-1] <= cutoff
            ]
            for k in expired_keys:
                local_windows.pop(k, None)
            if len(local_windows) >= 4096:
                local_windows.pop(next(iter(local_windows)), None)
        bucket = deque()
        local_windows[rk] = bucket
    while bucket and bucket[0] <= cutoff:
        bucket.popleft()
    if len(bucket) >= safe_limit:
        retry_after = max(1, math.ceil((bucket[0] + float(safe_window)) - now))
        return False, 0, retry_after
    bucket.append(now)
    return True, max(0, safe_limit - len(bucket)), 0
