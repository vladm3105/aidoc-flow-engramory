"""Neo4jGraphAdapter — GraphPort implementation backed by Neo4j.

The graph in Neo4j is a rebuildable projection (ADR-03 / ADR-05):
PostgreSQL remains the canonical source of truth for entities and relations.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, TypeVar

from neo4j import AsyncDriver, AsyncGraphDatabase

from engramory.core.circuit_breaker import CircuitBreaker, CircuitOpenError
from engramory.core.models import ValidationError

_T = TypeVar("_T")

logger = logging.getLogger(__name__)

_RESERVED_NEO4J_PROPS = frozenset({"uid", "id", "tenant_id", "project_id"})

DEFAULT_NEO4J_URI = "bolt://localhost:7687"
DEFAULT_NEO4J_USER = "neo4j"
DEFAULT_NEO4J_PASSWORD = "change_me"  # nosec B105  # reason: local dev default placeholder when NEO4J_PASSWORD is unset

_IDENT_RE = re.compile(r"\A[A-Za-z0-9_]+\Z")


def _validate_tenant_id(tenant_id: str) -> str:
    """Validate Neo4j tenant identifier (non-empty and free of ':' delimiters or control chars)."""
    if not tenant_id or ":" in tenant_id or any(ch in tenant_id for ch in ("\n", "\r", "\x00")):
        raise ValidationError(f"Invalid tenant_id for Neo4j graph: {tenant_id!r}")
    return tenant_id


def _node_uid(tenant_id: str, node_id: str) -> str:
    """Build collision-free Neo4j node UID, rejecting empty or ':'-containing tenant IDs."""
    return f"{_validate_tenant_id(tenant_id)}:{node_id}"


def _sanitize_props(props: Mapping[str, Any] | None) -> tuple[str, Any, dict[str, Any]]:
    raw = dict(props or {})
    tenant_raw = raw.get("tenant_id") if "tenant_id" in raw else "default"
    tenant_id = _validate_tenant_id(str(tenant_raw if tenant_raw is not None else ""))
    project_id = raw.get("project_id")
    clean = {k: v for k, v in raw.items() if k not in _RESERVED_NEO4J_PROPS}
    return tenant_id, project_id, clean


def _sanitize_ident(ident: str, kind: str) -> str:
    """Validate identifier contains only alphanumeric characters or underscores."""
    if not _IDENT_RE.fullmatch(ident):
        raise ValueError(f"invalid {kind} identifier: {ident!r}")
    return ident


def _scope_cypher_params(
    *,
    tenant_id: str,
    project_id: str | None,
    domain_id: str | None,
    allowed_scopes: Sequence[str] | None,
    agent_id: str | None = None,
) -> dict[str, Any]:
    granted = set(allowed_scopes) if allowed_scopes is not None else set()
    return {
        "tenant_id": tenant_id,
        "project_id": project_id,
        "domain_id": domain_id,
        "agent_id": agent_id,
        "has_scope_filter": allowed_scopes is not None,
        "inc_domain": ("domain" in granted or "space" in granted)
        if allowed_scopes is not None
        else bool(domain_id),
        "inc_space": ("space" in granted) if allowed_scopes is not None else False,
    }


def _cypher_node_scope_clause(var: str) -> str:
    return (
        f"((($tenant_id = 'default' AND {var}.tenant_id IS NULL) OR {var}.tenant_id = $tenant_id) "
        f"AND (($project_id IS NULL AND $domain_id IS NULL AND NOT $has_scope_filter) "
        f"OR ($inc_space AND {var}.scope = 'space') "
        f"OR (({var}:MEDIA_BLOB OR {var}:CONCEPT) AND {var}.scope = 'shared') "
        f"OR ($inc_domain AND $domain_id IS NOT NULL AND {var}.domain_id = $domain_id "
        f"    AND (coalesce({var}.scope, '') = 'domain' OR {var}.project_id IS NULL)) "
        f"OR ($project_id IS NOT NULL AND {var}.project_id = $project_id)) "
        f"AND (coalesce({var}.scope, '') <> 'agent' "
        f"     OR ($agent_id IS NOT NULL AND {var}.agent_id = $agent_id)))"
    )


def _cypher_edge_scope_clause(var: str) -> str:
    return (
        f"(($project_id IS NULL AND $domain_id IS NULL AND NOT $has_scope_filter) "
        f"OR ($inc_space AND {var}.scope = 'space') "
        f"OR ($inc_domain AND $domain_id IS NOT NULL AND {var}.domain_id = $domain_id) "
        f"OR ($project_id IS NOT NULL AND {var}.project_id = $project_id))"
    )


def _safe_neo4j_record_props(record: Mapping[str, Any], *, tenant_id: str) -> dict[str, Any]:
    raw_props = dict(record.get("properties") or {})
    if "uid" in raw_props:
        raw_props["tenant_id"] = tenant_id
    return raw_props


class Neo4jGraphAdapter:
    """GraphPort implementation using asynchronous Neo4j Bolt driver."""

    def __init__(
        self,
        uri: str | None = None,
        auth: tuple[str, str] | None = None,
        driver: AsyncDriver | None = None,
        *,
        circuit_breaker: CircuitBreaker | None = None,
        cb_failure_threshold: int | None = None,
        cb_recovery_timeout_sec: float | None = None,
    ) -> None:
        resolved_uri = (
            uri or os.getenv("ENGRAMORY_GRAPH_URL") or os.getenv("NEO4J_URI") or DEFAULT_NEO4J_URI
        )
        self._uri: str = resolved_uri
        user: str = (
            (auth[0] if auth else None)
            or os.getenv("ENGRAMORY_GRAPH_USER")
            or os.getenv("NEO4J_USER")
            or DEFAULT_NEO4J_USER
        )
        password: str = (
            (auth[1] if auth else None)
            or os.getenv("ENGRAMORY_GRAPH_PASSWORD")
            or os.getenv("NEO4J_PASSWORD")
            or DEFAULT_NEO4J_PASSWORD
        )
        self._auth: tuple[str, str] = (user, password)
        self._driver = driver or AsyncGraphDatabase.driver(self._uri, auth=self._auth)
        thresh = (
            int(cb_failure_threshold)
            if cb_failure_threshold is not None
            else int(os.getenv("ENGRAMORY_GRAPH_CB_THRESHOLD", "5"))
        )
        reset_sec = (
            float(cb_recovery_timeout_sec)
            if cb_recovery_timeout_sec is not None
            else float(os.getenv("ENGRAMORY_GRAPH_CB_RESET_SEC", "30.0"))
        )
        self._breaker = circuit_breaker or CircuitBreaker(
            "neo4j",
            failure_threshold=thresh,
            recovery_timeout_sec=reset_sec,
        )

    async def _exec_cb(self, fn: Callable[[], Awaitable[_T]]) -> _T:
        if not self._breaker.allow_request():
            raise CircuitOpenError("Neo4jGraphAdapter circuit breaker is open")
        try:
            result = await fn()
        except asyncio.CancelledError:
            self._breaker.record_cancelled()
            raise
        except Exception:
            self._breaker.record_failure()
            raise
        self._breaker.record_success()
        return result

    async def close(self) -> None:
        """Close the underlying Neo4j driver connection pool."""
        await self._driver.close()

    async def __aenter__(self) -> Neo4jGraphAdapter:
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.close()

    async def init_schema(self) -> None:
        """Ensure uniqueness constraints and indexes exist in Neo4j."""
        drop_old = "DROP CONSTRAINT entity_id_unique IF EXISTS"
        query = (
            "CREATE CONSTRAINT entity_uid_unique IF NOT EXISTS "
            "FOR (n:Entity) REQUIRE n.uid IS UNIQUE"
        )
        async with self._driver.session() as session:
            try:
                await session.run(drop_old)
            except Exception as exc:
                logger.debug("Optional legacy constraint drop skipped: %s", exc)
            await session.run(query)

    async def upsert_node(
        self,
        *,
        id: str,
        labels: Sequence[str],
        props: Mapping[str, Any] | None = None,
    ) -> None:
        """Insert or update a node with given labels and properties."""
        sanitized_labels = [_sanitize_ident(label, "label") for label in labels]
        tenant_id, project_id, clean_props = _sanitize_props(props)
        node_uid = _node_uid(tenant_id, id)

        # Build Cypher with sanitized labels appended
        label_str = ":Entity"
        for label in sanitized_labels:
            if label != "Entity":
                label_str += f":`{label}`"

        query = f"""
        MERGE (n:Entity {{uid: $uid}})
        ON CREATE SET
            n.id = $id, n.tenant_id = $tenant_id, n.project_id = $project_id,
            n{label_str}, n += $props
        ON MATCH SET
            n += CASE
                WHEN ($project_id IS NULL OR n.project_id = $project_id OR n.scope = 'shared')
                THEN $props
                ELSE {{}}
            END
        FOREACH (_ IN CASE
            WHEN ($project_id IS NULL OR n.project_id = $project_id OR n.scope = 'shared')
            THEN [1]
            ELSE []
        END | SET n{label_str})
        """

        async def _run() -> None:
            async with self._driver.session() as session:
                await session.run(
                    query,
                    {
                        "uid": node_uid,
                        "id": id,
                        "tenant_id": tenant_id,
                        "project_id": project_id,
                        "props": clean_props,
                    },
                )

        await self._exec_cb(_run)

    async def upsert_edge(
        self,
        *,
        src: str,
        dst: str,
        rel: str,
        props: Mapping[str, Any] | None = None,
    ) -> None:
        """Insert or update a directed relationship src -[rel]-> dst."""
        sanitized_rel = _sanitize_ident(rel, "relationship type")
        tenant_id, project_id, clean_props = _sanitize_props(props)
        src_uid = _node_uid(tenant_id, src)
        dst_uid = _node_uid(tenant_id, dst)

        query = f"""
        MERGE (a:Entity {{uid: $src_uid}})
        ON CREATE SET a.id = $src, a.tenant_id = $tenant_id, a.project_id = $project_id
        MERGE (b:Entity {{uid: $dst_uid}})
        ON CREATE SET b.id = $dst, b.tenant_id = $tenant_id, b.project_id = $project_id
        WITH a, b
        WHERE (a.tenant_id = $tenant_id OR ($tenant_id = 'default' AND a.tenant_id IS NULL))
          AND (b.tenant_id = $tenant_id OR ($tenant_id = 'default' AND b.tenant_id IS NULL))
          AND ($project_id IS NULL OR a.project_id IS NULL OR a.project_id = $project_id)
          AND ($project_id IS NULL OR b.project_id IS NULL OR b.project_id = $project_id)
        MERGE (a)-[r:`{sanitized_rel}`]->(b)
        ON CREATE SET r.tenant_id = $tenant_id, r.project_id = $project_id, r += $props
        ON MATCH SET
            r += CASE
                WHEN ($project_id IS NULL OR r.project_id = $project_id OR r.scope = 'shared')
                THEN $props
                ELSE {{}}
            END
        """

        async def _run() -> None:
            async with self._driver.session() as session:
                await session.run(
                    query,
                    {
                        "src_uid": src_uid,
                        "dst_uid": dst_uid,
                        "src": src,
                        "dst": dst,
                        "tenant_id": tenant_id,
                        "project_id": project_id,
                        "props": clean_props,
                    },
                )

        await self._exec_cb(_run)

    async def neighbors(
        self,
        *,
        id: str,
        rel: str | None = None,
        depth: int = 1,
        tenant_id: str = "default",
        project_id: str | None = None,
        domain_id: str | None = None,
        allowed_scopes: Sequence[str] | None = None,
        agent_id: str | None = None,
    ) -> Sequence[Mapping[str, Any]]:
        """Return nodes reachable from `id` within `depth` hops (bounded traversal)."""
        safe_depth = max(1, min(depth, 5))
        if rel:
            sanitized_rel = _sanitize_ident(rel, "relationship type")
            rel_pattern = f":`{sanitized_rel}`*1..{safe_depth}"
        else:
            rel_pattern = f"*1..{safe_depth}"

        node_uid = _node_uid(tenant_id, id)
        prefixed_id = (
            f"{project_id}:{id}" if project_id and not id.startswith(f"{project_id}:") else id
        )
        prefixed_uid = _node_uid(tenant_id, prefixed_id)
        start_clause = _cypher_node_scope_clause("n")
        hop_clause = _cypher_node_scope_clause("x")
        end_clause = _cypher_node_scope_clause("m")
        edge_clause = _cypher_edge_scope_clause("r")
        query = f"""
        MATCH (n:Entity)
        WHERE (n.uid = $uid OR n.uid = $prefixed_uid OR n.id = $id OR n.id = $prefixed_id)
          AND {start_clause}
        MATCH p = (n)-[{rel_pattern}]-(m:Entity)
        WHERE m <> n
          AND {end_clause}
          AND ALL(x IN nodes(p) WHERE {hop_clause})
          AND ALL(r IN relationships(p) WHERE {edge_clause})
        RETURN DISTINCT m.id AS id, labels(m) AS labels, properties(m) AS properties
        """
        params = {
            "uid": node_uid,
            "prefixed_uid": prefixed_uid,
            "id": id,
            "prefixed_id": prefixed_id,
            **_scope_cypher_params(
                tenant_id=tenant_id,
                project_id=project_id,
                domain_id=domain_id,
                allowed_scopes=allowed_scopes,
                agent_id=agent_id,
            ),
        }

        async def _run() -> list[Mapping[str, Any]]:
            async with self._driver.session() as session:
                result = await session.run(query, params)
                records = await result.data()
                return [
                    {
                        "id": record["id"],
                        "labels": [lbl for lbl in record["labels"] if lbl != "Entity"],
                        "properties": _safe_neo4j_record_props(record, tenant_id=tenant_id),
                    }
                    for record in records
                ]

        return await self._exec_cb(_run)

    async def ancestors(
        self,
        *,
        id: str,
        rel: str | None = None,
        depth: int = 6,
        tenant_id: str = "default",
        project_id: str | None = None,
        domain_id: str | None = None,
        allowed_scopes: Sequence[str] | None = None,
        agent_id: str | None = None,
        exclude_memory: bool = True,
    ) -> Sequence[Mapping[str, Any]]:
        """Return upstream ancestor nodes reachable from `id` (directed out-edges)."""
        safe_depth = max(1, min(depth, 10))
        if rel:
            sanitized_rel = _sanitize_ident(rel, "relationship type")
            rel_pattern = f":`{sanitized_rel}`*1..{safe_depth}"
        else:
            rel_pattern = f"*1..{safe_depth}"

        src_uid = _node_uid(tenant_id, id)
        prefixed_id = (
            f"{project_id}:{id}" if project_id and not id.startswith(f"{project_id}:") else id
        )
        prefixed_uid = _node_uid(tenant_id, prefixed_id)
        start_clause = _cypher_node_scope_clause("n")
        hop_clause = _cypher_node_scope_clause("x")
        end_clause = _cypher_node_scope_clause("m")
        edge_clause = _cypher_edge_scope_clause("r")
        query = f"""
        MATCH (n:Entity)
        WHERE (n.uid = $uid OR n.uid = $prefixed_uid OR n.id = $id OR n.id = $prefixed_id)
          AND {start_clause}
        MATCH p = (n)-[{rel_pattern}]->(m:Entity)
        WHERE m <> n
          AND (NOT $exclude_memory OR NOT m:MEMORY)
          AND {end_clause}
          AND ALL(x IN nodes(p) WHERE (NOT $exclude_memory OR NOT x:MEMORY) AND {hop_clause})
          AND ALL(r IN relationships(p) WHERE {edge_clause})
        RETURN DISTINCT m.id AS id, labels(m) AS labels, properties(m) AS properties
        """
        params = {
            "uid": src_uid,
            "prefixed_uid": prefixed_uid,
            "id": id,
            "prefixed_id": prefixed_id,
            "exclude_memory": exclude_memory,
            **_scope_cypher_params(
                tenant_id=tenant_id,
                project_id=project_id,
                domain_id=domain_id,
                allowed_scopes=allowed_scopes,
                agent_id=agent_id,
            ),
        }

        async def _run() -> list[Mapping[str, Any]]:
            async with self._driver.session() as session:
                result = await session.run(query, params)
                records = await result.data()
                return [
                    {
                        "id": record["id"],
                        "labels": [lbl for lbl in record["labels"] if lbl != "Entity"],
                        "properties": _safe_neo4j_record_props(record, tenant_id=tenant_id),
                    }
                    for record in records
                ]

        return await self._exec_cb(_run)

    async def descendants(
        self,
        *,
        id: str,
        rel: str | None = None,
        depth: int = 6,
        tenant_id: str = "default",
        project_id: str | None = None,
        domain_id: str | None = None,
        allowed_scopes: Sequence[str] | None = None,
        agent_id: str | None = None,
        exclude_memory: bool = True,
    ) -> Sequence[Mapping[str, Any]]:
        """Return downstream descendant nodes reachable from `id` (directed in-edges)."""
        safe_depth = max(1, min(depth, 10))
        if rel:
            sanitized_rel = _sanitize_ident(rel, "relationship type")
            rel_pattern = f":`{sanitized_rel}`*1..{safe_depth}"
        else:
            rel_pattern = f"*1..{safe_depth}"

        dst_uid = _node_uid(tenant_id, id)
        prefixed_id = (
            f"{project_id}:{id}" if project_id and not id.startswith(f"{project_id}:") else id
        )
        prefixed_uid = _node_uid(tenant_id, prefixed_id)
        start_clause = _cypher_node_scope_clause("n")
        hop_clause = _cypher_node_scope_clause("x")
        end_clause = _cypher_node_scope_clause("m")
        edge_clause = _cypher_edge_scope_clause("r")
        query = f"""
        MATCH (n:Entity)
        WHERE (n.uid = $uid OR n.uid = $prefixed_uid OR n.id = $id OR n.id = $prefixed_id)
          AND {start_clause}
        MATCH p = (m:Entity)-[{rel_pattern}]->(n)
        WHERE m <> n
          AND (NOT $exclude_memory OR NOT m:MEMORY)
          AND {end_clause}
          AND ALL(x IN nodes(p) WHERE (NOT $exclude_memory OR NOT x:MEMORY) AND {hop_clause})
          AND ALL(r IN relationships(p) WHERE {edge_clause})
        RETURN DISTINCT m.id AS id, labels(m) AS labels, properties(m) AS properties
        """
        params = {
            "uid": dst_uid,
            "prefixed_uid": prefixed_uid,
            "id": id,
            "prefixed_id": prefixed_id,
            "exclude_memory": exclude_memory,
            **_scope_cypher_params(
                tenant_id=tenant_id,
                project_id=project_id,
                domain_id=domain_id,
                allowed_scopes=allowed_scopes,
                agent_id=agent_id,
            ),
        }

        async def _run() -> list[Mapping[str, Any]]:
            async with self._driver.session() as session:
                result = await session.run(query, params)
                records = await result.data()
                return [
                    {
                        "id": record["id"],
                        "labels": [lbl for lbl in record["labels"] if lbl != "Entity"],
                        "properties": _safe_neo4j_record_props(record, tenant_id=tenant_id),
                    }
                    for record in records
                ]

        return await self._exec_cb(_run)

    async def delete_node(
        self, *, id: str, tenant_id: str = "default", project_id: str | None = None
    ) -> None:
        """Delete a node and its attached relationships from Neo4j."""
        node_uid = _node_uid(tenant_id, id)
        query = """
        MATCH (n:Entity {uid: $uid})
        WHERE (n.tenant_id = $tenant_id OR ($tenant_id = 'default' AND n.tenant_id IS NULL))
          AND ($project_id IS NULL OR n.project_id = $project_id)
        DETACH DELETE n
        """
        async with self._driver.session() as session:
            await session.run(
                query,
                {"uid": node_uid, "tenant_id": tenant_id, "project_id": project_id},
            )

    async def delete_edge(
        self,
        *,
        src: str,
        dst: str,
        rel: str | None = None,
        tenant_id: str = "default",
        project_id: str | None = None,
    ) -> None:
        """Delete relationship(s) between src and dst from Neo4j."""
        src_uid = _node_uid(tenant_id, src)
        dst_uid = _node_uid(tenant_id, dst)
        if rel:
            sanitized_rel = _sanitize_ident(rel, "relationship type")
            rel_clause = f"[r:`{sanitized_rel}`]"
        else:
            rel_clause = "[r]"

        query = f"""
        MATCH (a:Entity {{uid: $src_uid}})-{rel_clause}->(b:Entity {{uid: $dst_uid}})
        WHERE (a.tenant_id = $tenant_id OR ($tenant_id = 'default' AND a.tenant_id IS NULL))
          AND (b.tenant_id = $tenant_id OR ($tenant_id = 'default' AND b.tenant_id IS NULL))
          AND ($project_id IS NULL OR r.project_id = $project_id)
        DELETE r
        """
        async with self._driver.session() as session:
            await session.run(
                query,
                {
                    "src_uid": src_uid,
                    "dst_uid": dst_uid,
                    "tenant_id": tenant_id,
                    "project_id": project_id,
                },
            )

    async def purge_stale_nodes(
        self,
        *,
        tenant_id: str,
        active_ids: Sequence[str],
        project_id: str | None = None,
        exclude_kb_labels: bool = True,
    ) -> int:
        """Delete any nodes belonging to tenant_id (and optional project_id)
        whose IDs are not in active_ids.
        """
        _validate_tenant_id(tenant_id)
        active_uids = [_node_uid(tenant_id, i) for i in active_ids]
        where_clauses = [
            "(n.tenant_id = $tenant_id OR ($tenant_id = 'default' AND n.tenant_id IS NULL))",
            "NOT n.uid IN $active_uids",
        ]
        if exclude_kb_labels:
            where_clauses.insert(1, "NOT (n:DOCUMENT OR n:SECTION OR n:MEDIA_BLOB OR n:CONCEPT)")
            where_clauses.insert(2, "NOT n:MEMORY")
        params: dict[str, Any] = {"tenant_id": tenant_id, "active_uids": active_uids}
        if project_id:
            where_clauses.append("n.project_id = $project_id")
            params["project_id"] = project_id

        query = f"""
        MATCH (n:Entity)
        WHERE {" AND ".join(where_clauses)}
        WITH collect(n) AS nodes, count(n) AS cnt
        FOREACH (x IN nodes | DETACH DELETE x)
        RETURN cnt
        """

        async def _run() -> int:
            async with self._driver.session() as session:
                result = await session.run(query, params)
                rec = await result.single()
                return int(rec["cnt"]) if rec and rec["cnt"] is not None else 0

        return await self._exec_cb(_run)
