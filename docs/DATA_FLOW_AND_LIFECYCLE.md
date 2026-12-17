---
id: doc-engramory-data-flow-lifecycle
title: "Data Flow, Lifecycle & Graph Retrieval Architecture"
kind: architecture
domain: aidoc-flow-engramory
namespace: ns:platform
status: active
autonomy_tier: green
watched_paths:
  - "src/engramory/access/surface.py"
  - "src/engramory/core/memory_cache.py"
  - "src/engramory/core/repository.py"
last_verified: 2026-12-16
---

# Data Flow, Lifecycle & Graph Retrieval Architecture

## 1. Architectural Foundation & Topology

Engramory separates persistent canonical state, low-latency fail-open caching, and relational graph traversal according to **ADR-01** (PostgreSQL Spine), **ADR-02** (Ports & Adapters), **ADR-05** (Rebuildable Projections), and **ADR-12** (3-Tier Valkey Cache & 24x7 Hardening).

```text
 ┌────────────────────────┐
 │   Agent / Caller       │
 │   (MCP Gateway / CLI)  │
 └───────────┬────────────┘
             │
             ▼
 ┌────────────────────────┐
 │     AccessSurface      │
 │  (Authz, Token Budget) │
 └─────┬────────────┬─────┘
       │            │
       │ (1. Read/  │ (2. Graph Traversal /
       │  Write)    │     Projection)
       ▼            ▼
┌─────────────┐  ┌─────────────┐
│ PostgreSQL  │  │    Neo4j    │
│  (Canonical │  │ (Rebuildable│
│    Spine)   │  │ Projection) │
└─────────────┘  └─────────────┘
```

### Core Invariants

1. **PostgreSQL is the Single Source of Truth:** All entities, relationships, lineage, episodes, and knowledge sections are permanently committed to PostgreSQL tables (`graph_entities`, `graph_relations`, `memories`, `kb_sections`).
2. **Neo4j is an Unprivileged Projection:** Neo4j stores derived property graphs optimized for multi-hop graph traversals, shortest path calculations, and topological neighborhood discovery. Neo4j is never the independent source of truth. If Neo4j is lost or restarted, running `engramory graph reproject` reconstructs 100% of the graph from PostgreSQL.
3. **Ports & Adapters Isolation:** Core business logic and workers only import port protocols (`GraphPort`, `CachePort`) from `engramory.ports`. Vendor drivers (`neo4j`, `redis.asyncio`) are restricted to `engramory.adapters.dev.*`.
4. **Fail-Open Cache & Async Usage Telemetry (`ADR-12`):** `ValkeyCacheAdapter` (`CachePort`) caches L1 working memory, float32 query embeddings, and epoch-keyed L2/L0 reads behind fail-open handlers (`<= 150ms` timeout). Retrieval telemetry flushes asynchronously into `memory_usage_stats` (Migration `0014`), while Migration `0015` (`fk_memories_supersedes ON DELETE SET NULL`) supports FK-safe retention sweeps.

---

## 2. Tool & Capability Inventory: Insert, Update, Delete & Retrieve

> [!NOTE]
> For the complete architecture, real-world scale evaluation (1,180 files in `b-local-privy`), layer taxonomy, and sequence diagrams across all 10 SDD layers (`01_BRD` to `10_EVAL`), see [SDD Knowledge Graph Architecture](SDD_KNOWLEDGE_GRAPH_ARCHITECTURE.md) and [Valkey Cache & 24x7 Operations Runbook](runbooks/valkey_cache_and_24x7_ops.md).

| Surface / Layer | Insertion / Add | Update / Modify | Deletion / Retire | Retrieval / Query |
|---|---|---|---|---|
| **Agent Face (MCP / CLI / SPEC-01)** | `memory_add`<br>`memory_promote`<br>`memory_distill` (immediate self-scoped reflection via `ENGRAMORY_DISTILLER_MODEL`)<br>`memory_ingest_event`<br>`agent_profile_upsert`<br>`agent_brain_import`<br>`knowledge_ingest`<br>`knowledge_ingest_media`<br>`sdd_ingest` | `memory_supersede` (atomic supersession)<br>`agent_profile_upsert`<br>`memory_feedback`<br>`knowledge_ingest` (upsert) | `memory_forget` (soft retire; sets `valid_to=now()`)<br>`agent_space_offboard` (retire private L2 + purge private L1 + delete L3 profile) | `memory_search` (`memory_types`, `include_knowledge`, `expand_graph`, `brain_variant`, `specialization`)<br>`memory_recent_episodes` (L1 hot buffer + PG fallback)<br>`knowledge_search`<br>`agent_profile_get` · `agent_roster_list`<br>`agent_brain_export` · `agent_brain_compare`<br>`memory_learning_health`<br>`graph_neighbors` · `sdd_context_slice` · `sdd_blast_radius` |
| **Access Surface (`AccessSurface`)** | `memory_add(...)`<br>`memory_distill(...)`<br>`memory_promote(...)`<br>`agent_profile_upsert(...)`<br>`agent_brain_import(...)`<br>`knowledge_ingest(...)`<br>`knowledge_ingest_media(...)` | `memory_supersede(...)`<br>`knowledge_ingest(...)`<br>`agent_profile_upsert(...)`<br>`memory_feedback(...)` | `memory_forget(...)` (soft delete)<br>`agent_space_offboard(...)` (transactional tenant cleanup) | `memory_search(..., memory_types=..., include_knowledge=True, expand_graph=True)`<br>`memory_recent_episodes(...)`<br>`knowledge_search(...)` · `agent_roster_list(...)`<br>`agent_brain_export(...)` · `agent_brain_compare(...)`<br>`graph_neighbors` · `context_slice` · `blast_radius` |
| **Canonical Repo (`Repository`)** | `add_episode`<br>`upsert_memory` (with `embedding` / `copy_embedding_from_id`)<br>`upsert_agent_profile`<br>`upsert_kb_section`<br>`upsert_graph_entity` · `upsert_graph_relation` | `upsert_agent_profile`<br>`upsert_kb_section`<br>`record_feedback`<br>`RetrievalTelemetryBatcher` (`memory_usage_stats` sidecar, Migration `0014`) | `retire_memory` (soft: `status='superseded'`)<br>Batched retention pruning (Migration `0015` `fk_memories_supersedes ON DELETE SET NULL`)<br>`offboard_agent_space`<br>`delete_graph_entity` · `delete_graph_relation` | `get_memories` (`memory_types`, `brain_variant`, `specialization`, confidence/trust/decay ranking)<br>`get_recent_episodes`<br>`find_existing_promoted_memory`<br>`list_agent_profiles` · `get_brain_variant_metrics`<br>`search_kb_sections` (3-leg RRF)<br>`get_graph_entity` · `list_graph_entities` · `list_graph_relations` |
| **Cache & Graph Adapters (`ValkeyCacheAdapter`, `Neo4jGraphAdapter`)** | `ValkeyCacheAdapter` (L1 ring buffer, float32 embeddings, nonce epochs)<br>`Neo4jGraphAdapter.upsert_node` · `upsert_edge` | Nonce-epoch atomic `INCR` on writes (`eng:epoch:{h}`)<br>`upsert_node` (`MERGE ... SET +=`) · `upsert_edge` | `purge_agent_cache` (`eng:l1:sessidx:{h}`)<br>`delete_node` · `delete_edge` | Fail-open `get`/`mget` (`eng:l1:*`, `eng:emb:*`, `eng:l2s:*`, `eng:l0k:*`, `eng:prof:*`)<br>`neighbors` · `ancestors` · `descendants` |

---

## 3. Sequential Data Flow Diagrams & Explanations

### 3.1 Document & Knowledge Insertion Sequence

```mermaid
sequenceDiagram
    autonumber
    participant Agent as Agent (MCP / CLI)
    participant Surface as AccessSurface
    participant Authz as Authz Wall
    participant Repo as Repository (Postgres)
    participant Worker as Projection Worker
    participant Neo4j as Neo4jGraphAdapter

    Agent->>Surface: knowledge_ingest / memory_add
    Surface->>Authz: _decide(ctx, action, target_scope)
    Authz-->>Surface: AuthzDecision(allowed=True)
    Surface->>Repo: upsert_kb_section / upsert_graph_entity
    Note over Repo: PostgreSQL commits canonical row<br/>ON CONFLICT DO UPDATE
    Repo-->>Surface: entity_id / section_id
    
    alt Asynchronous or Direct Graph Projection
        Worker->>Repo: read unprojected / updated entities
        Repo-->>Worker: GraphEntity / GraphRelation records
        Worker->>Neo4j: upsert_node(id, labels, props) / upsert_edge(...)
        Note over Neo4j: MERGE (n:Entity {id: $id})<br/>SET n += $props
        Neo4j-->>Worker: success
    end

    Surface-->>Agent: Confirmation & Resource ID
```

#### Detailed Step-by-Step Explanation

1. **Invocation:** An agent or worker calls `knowledge_ingest` or `memory_add` via the MCP gateway or CLI face, providing content, scope, and metadata.
2. **Authorization Enforcement:** `AccessSurface` invokes `_decide(ctx, action, target_scope)`. The authorization guard evaluates the caller's verified claims (`ActorContext`) against `KNOWN_ACTIONS` and the visibility ladder (`agent → project → domain → space`), enforcing a default-deny, fail-closed posture.
3. **Authorization Grant:** If the actor has sufficient grants for the requested scope and tenant, an `AuthzDecision(allowed=True)` is issued.
4. **Canonical Ingestion in PostgreSQL:** `Repository.upsert_graph_entity()` executes an atomic parameterized `INSERT INTO graph_entities (...) ON CONFLICT (tenant_id, id) DO UPDATE`. PostgreSQL guarantees ACID durability and issues a row write with audit timestamps.
5. **Ingestion Confirmation:** The database transaction commits, and `Repository` returns the confirmed resource identifier.
6. **Projection Trigger:** Either inline during `sdd_ingest` / `KnowledgeCore.ingest_documents_batch` or via `engramory graph reproject`, the entities and relationships are retrieved from PostgreSQL.
7. **Entity Read:** The projection pass receives typed `GraphEntity` and `GraphRelation` instances containing structured properties and tenant tags.
8. **Projection to Neo4j:** `KnowledgeCore` invokes `Neo4jGraphAdapter.upsert_node()` and `upsert_edge()` via `GraphPort`.
9. **Cypher Idempotent Upsert:** Neo4j executes parameterized Cypher:

   ```cypher
   MERGE (n:Entity {id: $id})
   SET n:ADR, n += $props
   ```

   Schema unique constraints ensure fast lookup and eliminate duplicate nodes.
10. **Projection Success:** Neo4j acknowledges the graph mutation.
11. **Agent Response:** The agent receives a successful confirmation payload containing the resource ID, token cost, and audit verification.

---

### 3.2 Document & Memory Update Sequence (Immutability vs Upsert)

```mermaid
sequenceDiagram
    autonumber
    participant Agent as Agent
    participant Surface as AccessSurface
    participant Repo as Repository (Postgres)
    participant Neo4j as Neo4j (Projection)

    alt Knowledge Base Section / Entity Update
        Agent->>Surface: knowledge_ingest / sdd_ingest (updated content/props)
        Surface->>Repo: upsert_kb_section / upsert_graph_entity(id, props)
        Note over Repo: ON CONFLICT (tenant_id, id)<br/>DO UPDATE SET name=EXCLUDED.name, properties=EXCLUDED.properties, updated_at=NOW()
        Surface->>Neo4j: upsert_node(id, labels, updated_props)
        Note over Neo4j: MERGE (n:Entity {id: $id}) SET n += $props
        Surface-->>Agent: Update confirmed
    else Distilled Memory Update (Append-Only Superseding)
        Agent->>Surface: memory_forget(old_id) + memory_add / reflect
        Surface->>Repo: upsert_memory(new_memory, supersedes=old_id)
        Note over Repo: INSERT new memory row<br/>UPDATE old memory SET valid_to=NOW(), status='superseded'
        Surface-->>Agent: New memory created, old superseded
    end
```

#### Detailed Step-by-Step Explanation

- **Branch A: Governed Technical Knowledge Base & Graph Entities (In-Place Upsert):**
  1. An agent submits an updated specification or ADR through `knowledge_ingest` / `sdd_ingest`.
  2. `Repository.upsert_kb_section()` and `Repository.upsert_graph_entity()` execute upsert queries in PostgreSQL:

     ```sql
     INSERT INTO graph_entities (id, entity_type, name, tenant_id, domain_id, properties)
     VALUES (%s, %s, %s, %s, %s, %s)
     ON CONFLICT (tenant_id, id)
     DO UPDATE SET name = EXCLUDED.name, properties = EXCLUDED.properties, updated_at = NOW();
     ```

  3. The updated entity properties are propagated to Neo4j via `GraphPort.upsert_node()`, which applies `SET n += $props` to the existing node record without altering existing edges.
  4. Confirmation is returned to the agent.

- **Branch B: Cognitive Distillation & Episodic Memories (Append-Only Superseding):**
  1. Distilled memories (L1/L2) are **immutable by design** (ADR-05). Memories are never mutated in place.
  2. When an agent or distillation pass refines an existing memory, it retires the old memory (`memory_forget`) or constructs a new `Memory` row specifying `supersedes = old_memory_id`.
  3. `Repository.upsert_memory()` inserts the new memory row in PostgreSQL with a fresh UUID. Within the same transaction, it executes:

     ```sql
     UPDATE memories
     SET valid_to = now(), status = 'superseded'
     WHERE id = %(supersedes)s AND tenant_id = %(tenant_id)s;
     ```

  4. Full historical provenance, audit trails, and confidence metrics of previous reasoning cycles remain queryable for temporal audits.

---

### 3.3 Deletion & Invalidation Sequence

```mermaid
sequenceDiagram
    autonumber
    participant Agent as Agent
    participant Surface as AccessSurface
    participant Repo as Repository (Postgres)
    participant Neo4j as Neo4j (Projection)

    alt Soft Invalidation (Memories: memory_forget)
        Agent->>Surface: memory_forget(memory_id)
        Surface->>Repo: retire_memory(memory_id)
        Note over Repo: UPDATE memories<br/>SET valid_to = now(), status = 'superseded'<br/>(Audit trail and provenance preserved)
        Repo-->>Surface: ok
        Surface-->>Agent: Memory retired
    else Canonical Graph Entity Deletion (Repository / Sync Engine)
        Surface->>Repo: delete_graph_entity(id)
        Note over Repo: DELETE FROM graph_entities WHERE id = $id<br/>(PostgreSQL Foreign Key cascades to graph_relations)
        Repo-->>Surface: ok
        Surface->>Neo4j: delete_node(id)
        Note over Neo4j: MATCH (n:Entity {id: $id})<br/>DETACH DELETE n
        Neo4j-->>Surface: ok
    end
```

#### Detailed Step-by-Step Explanation

- **Branch A: Soft Invalidation for Memories (`memory_forget`):**
  1. The agent invokes `memory_forget(memory_id)`.
  2. `Repository.retire_memory()` executes:

     ```sql
     UPDATE memories
     SET valid_to = now(), status = 'superseded'
     WHERE id = %(id)s AND tenant_id = %(tenant_id)s AND valid_to IS NULL;
     ```

  3. No rows are permanently deleted. The memory is excluded from standard retrieval queries because `valid_to` is no longer null, but provenance and feedback history are preserved.
  4. `Repository` confirms the update; `AccessSurface` logs the retirement event.

- **Branch B: Canonical Graph Entity Deletion:**
  1. When an entity is decommissioned, `Repository.delete_graph_entity(id, tenant_id=...)` is called.
  2. In PostgreSQL, executing `DELETE FROM graph_entities WHERE id = %s AND tenant_id = %s` triggers the foreign key constraint:

     ```sql
     FOREIGN KEY (tenant_id, src_id) REFERENCES graph_entities (tenant_id, id) ON DELETE CASCADE,
     FOREIGN KEY (tenant_id, dst_id) REFERENCES graph_entities (tenant_id, id) ON DELETE CASCADE
     ```

     All incoming and outgoing relationships in `graph_relations` are automatically pruned.
  3. In Neo4j, `Neo4jGraphAdapter.delete_node(id=...)` executes:

     ```cypher
     MATCH (n:Entity {id: $id})
     DETACH DELETE n
     ```

     This atomically drops the node and all connected relationships from the graph projection.
  4. Confirmation is returned to the agent.

---

### 3.4 Agent Graph Retrieval & Hybrid Retrieval (GraphRAG) Sequence

```mermaid
sequenceDiagram
    autonumber
    participant Agent as Agent
    participant Surface as AccessSurface
    participant Repo as Repository (Postgres)
    participant Neo4j as Neo4j (GraphPort)

    alt Pattern 1: Direct Topological Traversal (graph_neighbors)
        Agent->>Surface: graph_neighbors(id='ADR-03', depth=2)
        Surface->>Surface: Check ActorContext scopes
        Surface->>Neo4j: neighbors(id='ADR-03', depth=2)
        Note over Neo4j: MATCH (n:Entity {id: $id})-[*1..2]-(m:Entity)<br/>RETURN DISTINCT m.id, labels(m), properties(m)
        Neo4j-->>Surface: list of connected neighbor records
        Surface-->>Agent: Neighbor entities with metadata & properties
    else Pattern 2: Hybrid GraphRAG (memory_search with expand_graph=True)
        Agent->>Surface: memory_search(query='storage architecture', expand_graph=True)
        Surface->>Repo: get_memories (Vector / text similarity)
        Repo-->>Surface: Top-K anchor memories
        loop For each anchor memory
            Surface->>Neo4j: neighbors(id=memory.id, depth=1)
            Neo4j-->>Surface: Connected concept & entity IDs
            Note over Surface: Inject into MemoryHit.provenance["related_entities"]
        end
        Surface-->>Agent: Fused memories + topological graph context
    end
```

#### Detailed Step-by-Step Explanation

- **Pattern 1: Direct Topological Traversal (`graph_neighbors`):**
  1. The agent requests graph neighbors of a specific node (e.g. `graph_neighbors(id='ADR-03', depth=2)`).
  2. `AccessSurface` verifies the caller's `ActorContext` permissions for action `"graph_neighbors"`.
  3. `AccessSurface` calls `GraphPort.neighbors()`. Depth is clamped between 1 and 5 hops to prevent combinatorial explosion.
  4. Neo4j executes the traversal:

     ```cypher
     MATCH (n:Entity {id: $id})-[*1..$depth]-(m:Entity)
     WHERE m.id <> $id
     RETURN DISTINCT m.id AS id, labels(m) AS labels, properties(m) AS properties
     ```

  5. Neo4j returns matching records. The adapter strips internal tags (`:Entity`) and returns clean structured dictionaries (`id`, `labels`, `properties`).
  6. The agent receives the neighborhood map showing upstream constraints and downstream dependencies.

- **Pattern 2: Hybrid GraphRAG (`memory_search` with `expand_graph=True`):**
  1. The agent searches for memories using natural language (e.g. `"storage architecture"`).
  2. PostgreSQL evaluates semantic similarity via `pgvector` (`embedding <=> query_vec`) or lexical BM25/`ts_lex` search.
  3. PostgreSQL returns the top-$k$ relevant anchor memories within the agent's token budget.
  4. For each anchor memory, `AccessSurface` queries Neo4j for 1-hop neighbors (`GraphPort.neighbors(id=memory.id, depth=1)`).
  5. Discovered connected entities are appended to `MemoryHit.provenance["related_entities"]`.
  6. The agent receives a consolidated payload containing both dense text summaries and topological graph linkages.

---

### 3.5 Virtual Employee Lifecycle: Multi-Model Distillation, Selective Promotion & Portable Brain Passport Sequence

For the complete Virtual Employee specification, see [VIRTUAL_EMPLOYEE_ARCHITECTURE.md](VIRTUAL_EMPLOYEE_ARCHITECTURE.md).

```mermaid
sequenceDiagram
    autonumber
    participant AgentA as Specialist Instance (Tenant A)
    participant Surface as AccessSurface
    participant Guard as PoisoningGuard
    participant Repo as Repository (Postgres)
    participant LLM as LLMPort (LiteLLM)

    AgentA->>Surface: memory_add(content, scope='agent', specializations=['stripe'])
    Surface->>Repo: add_episode(...)
    Note over Repo,LLM: reflect(brain_variant='claude-sonnet-4-6') & reflect(brain_variant='gemini-2.5-pro')
    AgentA->>Surface: agent_brain_compare(variant_a, variant_b, specialization='stripe')
    Surface->>Repo: get_brain_variant_metrics(...)
    Surface-->>AgentA: Comparative metrics & winning variant

    AgentA->>Surface: memory_promote(memory_id, target_scope='domain', evidence_ref='CHG-009')
    Surface->>Repo: find_existing_promoted_memory(...) + upsert_memory(copy_embedding_from_id)
    Surface-->>AgentA: Promoted skill visible in department ('billing')

    AgentA->>Surface: agent_brain_export(brain_variant='claude-sonnet-4-6', redact_terms=['acme'])
    Surface->>Guard: sanitize_portable_value(profile + skills)
    Surface-->>AgentA: BrainPassport (engramory.brain_passport.v1 + passport_sha256)

    AgentA->>Surface: agent_space_offboard(evidence_ref='CHG-009-OFFBOARD')
    Surface->>Repo: offboard_agent_space (retire private L2, delete private L1, keep project L1)

    AgentA->>Surface: agent_brain_import(ctx_tenant_b, passport, evidence_ref='CHG-009-IMPORT')
    Surface->>Surface: Verify passport_sha256 & agent_type compatibility
    Surface->>Guard: sanitize_portable_value + inspect_memory_write
    Surface->>LLM: embed(summaries) -> 1536-dim vectors
    Surface->>Repo: upsert_agent_profile + upsert_memory(embedding=vec)
    Surface-->>AgentA: Skills imported into Tenant B
```

---

## 4. Disaster Recovery & Projection Rebuild

Because Neo4j is strictly an unprivileged projection, disaster recovery requires zero tape or external database snapshots:

```bash
# 1. Wipe or redeploy Neo4j container
docker rm -f engramory-neo4j
docker compose up -d neo4j

# 2. Replay all entities and relationships from canonical PostgreSQL
uv run engramory graph reproject
```

Output:

```text
Re-projecting entities and relations from Postgres to Neo4j...
Projected 10 entities to Neo4j.
Projected 20 relations to Neo4j.
Graph re-projection complete: 10 entities, 20 relations.
```
