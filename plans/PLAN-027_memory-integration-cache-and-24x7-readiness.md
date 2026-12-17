<!-- plan-gate: v2 -->
# PLAN-027: Engramory Memory Type Integration, Near-Real-Time Valkey Cache & 24x7 Production Readiness

- **Status:** completed (closed out 2026-12-16 via `pc-task-1647`)
- **Author:** Antigravity Agent + Operator
- **Date:** 2026-12-06
- **Baseline:** Aligned with `platform-engramory` Gitea-primary promotion (`c79d79a`, `pc-task-1436`) and `platform-stage-ops` `PLAT-147` (`1a512ab`)
- **Target Repositories:** `platform-engramory` (`TASK-1`–`TASK-4`), `platform-stage-ops` (`TASK-5`)
- **Planned Chained Authorizing CHGs:**
  - `TASK-1`: `docs/sdd/09_CHG/CHG-014_memory-type-integration-distillation-and-ranking.yaml` (`SDD2C`, `yellow`)
  - `TASK-2`: `docs/sdd/09_CHG/CHG-015_valkey-near-realtime-memory-cache-and-l1-buffer.yaml` (`SDD2C`, `red` — `.aidoc/stack-policy.yaml` `redis>=5.2.0` allowlist)
  - `TASK-3`: `docs/sdd/09_CHG/CHG-016_l2-graphrag-worker-concurrency-and-async-telemetry.yaml` (`SDD2C`, `red` escalated from `yellow`, human consent)
  - `TASK-4`: `docs/sdd/09_CHG/CHG-017_24x7-sse-retention-rate-limits-and-otlp.yaml` (`SDD2C`, `red` escalated from `yellow`, human consent)
  - `TASK-5`: `platform-stage-ops` (`DIR2C`, `red` — `stage-valkey-cache` ACL, OpenBao runtime secrets, compose & digest-pinned OCI cutover)
- **Resolved Paperclip Tasks (`--env stage`) & Merged Commits:**
  - Umbrella: `pc-task-1450` (`platform-engramory`, `yellow`, `SDD2C`, `Resolved`)
  - Phase 0 (`SPEC-01..04` baseline): `pc-task-1488` (`platform-engramory`, `yellow`, human consent, `Resolved`, PR `#11` `7ef888e`)
  - `TASK-1` (`CHG-014`): `pc-task-1451` (`platform-engramory`, `yellow`, human consent, `Resolved`, PR `#12` `872319e`)
  - `TASK-2A` (`CachePort`/`ValkeyCacheAdapter` baseline): `pc-task-1492` (`platform-engramory`, `red`, human consent, `Resolved`, PR `#13` `94cc335`)
  - `TASK-2` (`CHG-015`): `pc-task-1452` (`platform-engramory`, `red`, human consent, `Resolved`, PR `#14` `d6a2bb6`, depends on `pc-task-1451`)
  - `TASK-3` (`CHG-016`): `pc-task-1453` (`platform-engramory`, `red` escalated from `yellow`, human consent, `Resolved`, PR `#15` `90932c8`, depends on `pc-task-1451`, `pc-task-1452`)
  - `TASK-4` (`CHG-017`): `pc-task-1454` (`platform-engramory`, `red` escalated from `yellow`, human consent, `Resolved`, PR `#16` `eb9b030`, depends on `pc-task-1452`, `pc-task-1453`)
  - `TASK-5` (`DIR2C`, `PLAT-161`): `pc-task-1455` (`platform-stage-ops`, `red`, human consent, `Resolved`, PR `#182` `c393cd3`, depends on `pc-task-1451`..`pc-task-1454`)
  - Drift reconciliation & governance closeout: `62e60cd` (PR `#19`) and `pc-task-1647` (`ADR-12` + Plane-B refresh + Valkey/24x7 ops runbook)
- **Selected Independent Review Lenses:** Google (Design Doc & SRE Invariants), Anthropic (Agent/Tool Contracts & Evaluation Loop), AWS (Well-Architected Reliability, Least Privilege & EaC), Microsoft (STRIDE Threat Modeling & Backward-Compatible Contracts)

---

## 1. Executive Summary & Gap-to-Phase Traceability

A live architectural review of `platform-engramory` (`v0.3.0`) against `24x7` production traffic requirements identified **16 concrete gaps** across agent usability, cross-type memory integration, horizontal concurrency, hot-path latency, and Stage runtime configuration. While PostgreSQL 18 (`episodes`, `memories`, `agent_profiles`, `kb_sections`, `graph_entities`), RLS isolation (`0011`), NATS JetStream (`NatsEventsAdapter`), and `stage-valkey-cache` (`valkey:8-alpine` on `platform-mesh`) are already provisioned, the memory layers are only partially integrated at runtime and lack any near-real-time caching tier.

| Gap ID | Category | Verified Defect / Missing Capability | Target Phase |
|---|---|---|---|
| `G1` | Agent Access | **5-minute L1 read-after-write blind spot:** `memory_add` writes L1 `episodes`, `memory_search` reads only L2 `memories`, no recent-L1 or working-memory MCP read tool exists, and default worker poll interval is `300s`. | `TASK-2` |
| `G2` | Agent Access | **Cognitive types invisible & unfilterable:** `memory_search` / `Repository.get_memories` accept no `memory_types` filter, and `MemoryHit` drops `memories.type` (`semantic` \| `episodic` \| `procedural`). | `TASK-1` |
| `G3` | Agent Access | **No atomic memory supersession:** `MemoryCore.forget` discards `superseded_by` (`del superseded_by`), and MCP lacks an atomic `memory_supersede` / `superseded_by` transition. | `TASK-1` |
| `G4` | Agent Access | **No agent-triggered reflection:** MCP exposes no `memory_distill` tool for self-scoped immediate reflection when an agent finishes a milestone. | `TASK-3` |
| `G5` | Integration | **Silent LLM distillation failure breaks `semantic`/`procedural` typing:** `reflect()` passes `"reflect-v1"` to `llm.chat()`, which `LiteLLMAdapter.chat()` forwards verbatim (failing against `chat` / Infiro route configs); `_synthesize_with_llm` catches `Exception` at `DEBUG` and falls back to verbatim `type="episodic"`. | `TASK-1`, `TASK-5` |
| `G6` | Integration | **Feedback & trust disconnected from retrieval ranking:** `ORDER BY` in `get_memories` ranks only by cosine similarity + `ts_rank_cd` + `ILIKE` + `valid_from DESC`; `confidence`, `source_trust`, and recency decay have zero ranking weight, while `MemoryHit.score` reports `confidence` instead of query relevance. | `TASK-1` |
| `G7` | Integration | **L2 Memory <-> GraphRAG unwired:** `memory_search(expand_graph=True)` queries `id=memory.id`, yet `distillation.py` never writes `graph_entities`/`graph_relations` for memories and `workers/runner.py` never runs `graph_projection`. | `TASK-3` |
| `G8` | Integration | **Consolidation collapses `brain_variant`/`type` & inverts `supersedes`:** `consolidate_memories` partitions without `type` or `provenance->>'brain_variant'` and writes `winner_id` into the loser's `supersedes` column. | `TASK-1` |
| `G9` | Integration | **Double embedding write:** `reflect()` writes `embedding` in `repo.upsert_memory()` and immediately issues a redundant `vector.upsert()` update on a second connection pool. | `TASK-1` |
| `G10` | 24x7 Perf | **Missing distillation sweep index:** `get_unreflected_episodes` and `get_active_agents_with_unreflected_episodes` join `m.provenance->>'episode_id' = e.id::text` without an expression index. | `TASK-1` |
| `G11` | 24x7 Scale | **No multi-worker concurrency fence or event wake-up:** `workers/runner.py` lacks per-`(tenant_id, agent_id)` advisory locks and only polls on `ENGRAMORY_REFLECT_INTERVAL_SEC`. | `TASK-3` |
| `G12` | 24x7 Perf | **Blocking HTTP & synchronous read-path write amplification:** `LiteLLMAdapter` uses unpooled `urllib.request.urlopen` per call with no embedding cache, and `log_retrievals` runs N `INSERT`s + `UPDATE memories SET retrieval_count = retrieval_count + 1` synchronously on every `memory_search`. | `TASK-1`, `TASK-2`, `TASK-3` |
| `G13` | 24x7 Scale | **SSE 100ms polling busy-loop & single-process sessions:** `sse_endpoint` spawns 2 `asyncio.Task`s every `0.1s` per idle client and keeps unbounded process-local `sessions`. | `TASK-4` |
| `G14` | 24x7 Ops | **No retention/archival, rate limits, circuit breakers, or live OTLP:** `episodes`, `audit_records`, `memory_retrievals`, and superseded rows grow unbounded; `OTEL_ENABLED` defaults to `false`; no per-tenant rate limiter or LiteLLM/Neo4j circuit breaker exists. | `TASK-4`, `TASK-5` |
| `G15` | Cache | **`CachePort` unimplemented & `valkey-cache` unwired:** `CachePort` is an unused `Protocol`, `AdapterSet` has no `cache` field, and Stage `engramory-mcp`/`engramory-worker` lack ACL-scoped `ENGRAMORY_CACHE_URL`. | `TASK-2`, `TASK-5` |
| `G16` | Stage Config | **Stage runtime defaults degrade cognition & observability:** Stage `compose.yaml` keeps `ENGRAMORY_REFLECT_INTERVAL_SEC=300`, `OTEL_ENABLED=false`, and lacks an explicit Infiro `ENGRAMORY_DISTILLER_MODEL` route setting. | `TASK-5` |

---

## 2. 4-Bucket Platform Applicability Audit

| Bucket | Repositories / Canons | Role & Scope in `PLAN-027` |
|---|---|---|
| **Bucket 1 — Core Runtime Dependencies** | PostgreSQL 18 + pgvector + RLS, `stage-valkey-cache` (`valkey:8-alpine`, ACL-protected), `platform-nats` (JetStream wake-up & experience events), `platform-litellm` (Infiro configured chat/distiller route + `embed` 1536d), `stage-neo4j` (`GraphPort`), `platform-security` (Authentik OIDC + Security Gate), `platform-openbao` (`/dev/shm` `0600` runtime secrets), `platform-paperclip` (`--env stage`) | Backs canonical L0–L3 persistence, low-latency L1/embedding/epoch-versioned cache, NATS-driven immediate distillation, LLM synthesis, GraphRAG projection, and Paperclip backlog tracking. |
| **Bucket 2 — Canons Embedded in `aiops-harness`** | `platform-docs`, `aidoc-context-tools`, `aidoc-flow-framework`, `aidoc-hybrid-ci`, `unified-test-suite`, `platform-technology_stack` (`.aidoc/stack-policy.yaml` `strict_allowlist: true`) | Governs `CHG-014`–`CHG-017` / `IPLAN` / `SLICE` 3-way parity, `DOC-FM-000` / `watched_paths` doc freshness, coverage floors, and explicit `red`-tier approval for adding `redis>=5.2.0` (`redis.asyncio`) to `.aidoc/stack-policy.yaml`. |
| **Bucket 3 — Conditional Light Integrations** | `platform-observability` (`otel-collector:4318` OTLP HTTP metrics/traces), `platform-stage-ops` (companion `DIR2C` EaC PR for `valkey-cache-acl`, OpenBao `ENGRAMORY_CACHE_URL`, config-driven Infiro `ENGRAMORY_DISTILLER_MODEL`, `OTEL_ENABLED=true`, systemd boot order, and digest-pinned OCI images) | Enables live Stage telemetry and provisions least-privilege `engramory` Valkey ACLs + runtime secrets via declarative EaC only (never manual SSH/container mutations). |
| **Bucket 4 — Excluded Non-Runtime / Role-Specific Planes** | `platform-chatwoot`, `platform-superset`, `platform-backup-dr` (covered by host `stage-postgres18` pgBackRest), `platform-edge-gateway` public internet ingress | Excluded; Engramory MCP stays private mesh / loopback only (`127.0.0.1:8005` + Traefik internal `platform-mesh`). |

---

## 3. Tier-1 Tactical Open Questions (4-Pillar Persona Matrix, 1.0–5.0)

### OQ-1: Valkey Client Library & `.aidoc/stack-policy.yaml` Compliance (`G15`)

- **Option 1 *(Selected)*: Adopt MIT-licensed `redis>=5.2.0` (`redis.asyncio`) behind `CachePort` via `red`-tier Stack-Policy Approval (`TASK-2`)**
  - Matches existing ecosystem precedent in `platform-paperclip` and `platform-security` against the approved `valkey:8-alpine` server, provides battle-tested async connection pooling, ACL auth (`redis://<user>:<credential>@<host>:<port>/<db>`), pipelines, Lua scripting, and Pub/Sub, and keeps `ports/cache.py` stdlib-only.
  - *Trade-off:* Requires `red`-tier Human Gate approval on `.aidoc/stack-policy.yaml` and `pyproject.toml` in `TASK-2`, isolated cleanly from `TASK-1`.
- **Option 2: Hand-Roll a Custom Stdlib `asyncio` RESP3 Client**
  - Implement raw TCP framing, ACL handshake, reconnect, and pooling in house.
  - *Trade-off:* Reinvents a brittle protocol client and violates industry-standard library guidance.
- **Option 3: PostgreSQL `UNLOGGED` Table Cache Only (Skip Valkey)**
  - Store query embeddings and L1 working sets in Postgres `UNLOGGED` tables.
  - *Trade-off:* Keeps read traffic on Postgres instead of offloading it and lacks sub-ms TTL/Pub/Sub/atomic `INCR` epoch counters.

| # | Option | 1. Arch & EaC | 2. Security & Blast | 3. User / Agent DX | 4. Platform Owner Ops | **Composite** |
|---|---|:---:|:---:|:---:|:---:|:---:|
| **1** | **(Selected) `redis>=5.2.0` (`redis.asyncio`) behind `CachePort` (`red`-gated `TASK-2`)** | **4.9** | **4.8** | **4.9** | **4.8** | **4.85** |
| **2** | Hand-Roll Custom Stdlib `asyncio` RESP3 Client | 2.4 | 2.8 | 3.2 | 2.2 | **2.65** |
| **3** | PostgreSQL `UNLOGGED` Table Cache Only | 3.5 | 4.3 | 3.6 | 3.3 | **3.68** |

*Auto-selected **Option 1** (`4.85 / 5.00`).*

### OQ-2: Near-Real-Time L1 Read-After-Write & Retrieval Telemetry Decoupling (`G1`, `G12`)

- **Option 1 *(Selected)*: Write-Through Valkey L1 Hot Buffer + NATS Reflection Wake-Up + Sidecar `memory_usage_stats` Async Batcher**
  - `memory_add` / `memory_ingest_event` write durably to Postgres `episodes`, push to a capped Valkey L1 list (`eng:l1:{tenant}:{agent}` + optional `session_id`), and publish a lightweight `engramory.reflect.wake.{tenant}.{agent}` NATS event. `memory_search` merges fresh unreflected L1 entries (falling back to recent Postgres `episodes` on cold cache) with L2 hits, always runs `authorize()` + `audit_records`, and buffers `memory_retrievals` + `memory_usage_stats` increments asynchronously (flushing pending records before `memory_feedback`).
  - *Trade-off:* Adds an async telemetry flusher and sidecar table `memory_usage_stats`, keeping write latency low and eliminating hot `UPDATE memories` MVCC bloat.
- **Option 2: Synchronous Inline LLM Distillation & Embedding Inside `memory_add`**
  - Run `llm.chat()` + `llm.embed()` + `upsert_memory()` synchronously inside every `memory_add` call.
  - *Trade-off:* Adds `500ms–3000ms` latency to agent writes and couples `memory_add` availability to LiteLLM uptime.
- **Option 3: Poll `episodes` Every `10s` with Synchronous `UPDATE memories` on Reads**
  - Lower `ENGRAMORY_REFLECT_INTERVAL_SEC` without a Valkey L1 buffer or telemetry decoupling.
  - *Trade-off:* Leaves up to a `10s` read-after-write race, increases idle DB polling, and retains MVCC write amplification on `memories`.

| # | Option | 1. Arch & EaC | 2. Security & Blast | 3. User / Agent DX | 4. Platform Owner Ops | **Composite** |
|---|---|:---:|:---:|:---:|:---:|:---:|
| **1** | **(Selected) Valkey L1 Buffer + NATS Wake + Sidecar `memory_usage_stats` Batcher** | **4.9** | **4.8** | **5.0** | **4.7** | **4.85** |
| **2** | Synchronous Inline LLM Distillation Inside `memory_add` | 3.1 | 3.4 | 2.5 | 2.8 | **2.95** |
| **3** | `10s` Polling + Synchronous `UPDATE memories` | 3.0 | 4.2 | 3.2 | 2.7 | **3.28** |

*Auto-selected **Option 1** (`4.85 / 5.00`).*

### OQ-3: Multi-Replica Cache Invalidation & Fail-Open Safety (`G15`)

- **Option 1 *(Selected)*: Monotonic Epoch Counters (`eng:epoch:{tenant}:{scope}`) Embedded in Cache Keys + Explicit Profile Delete + Fail-Open Degradation**
  - Every `memory_search` / `knowledge_search` cache key embeds `tenant_id`, `granted_levels`, `agent_id`/`project_id`/`domain_id`, `memory_types`, `brain_variant`, `specialization`, normalized query hash, `k`, `token_budget`, and the current per-`(tenant_id, scope)` epoch integer (`MGET`). Mutations (`upsert_memory`, `memory_promote`, `memory_forget`, `record_feedback`, `consolidate_memories`, `knowledge_ingest`) atomically `INCR` the affected epoch so stale results become unreachable immediately across all replicas. Valkey errors degrade cleanly to direct Postgres queries.
  - *Trade-off:* Adds one pipelined `MGET` before cache lookup; eliminates stale-read leaks on `memory_forget` or `harmful` quarantine.
- **Option 2: Short TTL-Only Expiration (e.g., `60s`) Without Mutation Invalidation**
  - Serve cached search responses until TTL expiry.
  - *Trade-off:* Can serve forgotten or quarantined (`harmful`) memories for up to `60s` — security/governance defect.
- **Option 3: `SCAN` + `DEL` Wildcard Purge on Every Write**
  - Enumerate and delete matching keys on mutation.
  - *Trade-off:* Causes $O(N)$ Valkey latency spikes under 24x7 multi-tenant traffic.

| # | Option | 1. Arch & EaC | 2. Security & Blast | 3. User / Agent DX | 4. Platform Owner Ops | **Composite** |
|---|---|:---:|:---:|:---:|:---:|:---:|
| **1** | **(Selected) Monotonic Epoch Keys + Explicit Profile Delete + Fail-Open** | **5.0** | **5.0** | **4.8** | **4.9** | **4.93** |
| **2** | TTL-Only Expiration Without Invalidation | 3.2 | 1.8 | 4.4 | 4.2 | **3.40** |
| **3** | `SCAN` + `DEL` Wildcard Purge | 2.8 | 4.3 | 3.5 | 2.3 | **3.23** |

*Auto-selected **Option 1** (`4.93 / 5.00`).*

### OQ-4: Distiller Model Resolution Across Dev & Stage (`G5`, `G16`)

- **Option 1 *(Selected)*: Decouple Provenance Tag (`distiller_version="reflect-v1"`) from Config-Driven Infiro Route (`ENGRAMORY_DISTILLER_MODEL` -> `ENGRAMORY_CHAT_MODEL` -> `"chat"`)**
  - Record `distiller="reflect-v1"` (or algorithm tag) in `provenance` while resolving the LiteLLM/Infiro `chat` model via `ENGRAMORY_DISTILLER_MODEL` (supporting **any configured Infiro route** defined at runtime rather than hardcoding `tier-fast:api`, which currently maps to an OpenRouter `:free` route on Stage; concrete Stage route configuration will be defined later), falling back to `ENGRAMORY_CHAT_MODEL`, then `"chat"`, and strip Markdown JSON code fences while logging `WARNING` + incrementing an OTLP counter on synthesis fallback.
  - *Trade-off:* Requires updating Stage `compose.yaml` (`TASK-5`) with env-configurable Infiro routing and distillation unit tests atomically (`TASK-1`).
- **Option 2: Add `reflect-v1` Alias to Stage `litellm_config.yaml` Only**
  - Keep passing `"reflect-v1"` as `model=` and alias it on Stage LiteLLM.
  - *Trade-off:* Breaks local dev (`config/litellm.config.yaml`) and couples model routing to algorithm version strings.
- **Option 3: Replace LLM Distillation with Deterministic Regex/Keyword Heuristics**
  - Classify `semantic`/`procedural`/`episodic` without calling `llm.chat()`.
  - *Trade-off:* Produces low-quality verbatim summaries and misclassifies complex technical episodes.

| # | Option | 1. Arch & EaC | 2. Security & Blast | 3. User / Agent DX | 4. Platform Owner Ops | **Composite** |
|---|---|:---:|:---:|:---:|:---:|:---:|
| **1** | **(Selected) Decouple Provenance Tag from `ENGRAMORY_DISTILLER_MODEL` + Fence Strip + `WARNING`** | **4.9** | **4.8** | **4.9** | **4.9** | **4.88** |
| **2** | Stage-Only `reflect-v1` LiteLLM Alias | 3.1 | 4.4 | 3.7 | 3.0 | **3.55** |
| **3** | Deterministic Keyword Heuristics Only | 3.3 | 4.6 | 2.6 | 4.1 | **3.65** |

*Auto-selected **Option 1** (`4.88 / 5.00`).*

---

## 4. Tier-2: Plan Architecture Decision Scorecard (100-Point 5-Pillar Well-Architected Model)

> Passing bar: `>= 80 / 100` total score; every individual pillar `>= 50%` of its max weight.

| Pillar | Max Pts | Minimum Floor (`>= 50%`) | Option A: Typed/Ranked Memory + 4-Tier Epoch-Invalidated Valkey Cache + NATS Wake + Stage EaC *(Selected)* | Option B: Postgres-Only Tuning Without Cache (`UNLOGGED` + Lower Poll Interval) | Option C: External Monolithic Memory SaaS / Sidecar Replacement |
|---|:---:|:---:|:---:|:---:|:---:|
| **1. Security, Fencing & Least Privilege** | 25 | `>= 12.5` | **24** *(Preserves fail-closed `authorize()` + `audit_records` on every cache hit, isolates keys by `tenant_id`/`scope`, enforces Valkey `~eng:*` ACL + OpenBao `/dev/shm`)* | **22** *(Preserves Postgres RLS but retains 300s/10s polling lag and lacks per-action sliding-window rate limiting)* | **11** *(FAILS floor: breaks canonical Postgres spine & RLS ownership guarantees)* |
| **2. Reliability, Rollback & Blast Radius** | 25 | `>= 12.5` | **23** *(Fail-open cache degradation, reversible `0014`/`0015` down-SQL, worker advisory locks, circuit breakers, event-driven SSE cap)* | **16** *(Hot `UPDATE memories` MVCC bloat and SSE busy-loop remain under 24x7 load)* | **13** *(Introduces split-brain sync failure domains)* |
| **3. Operational Excellence & EaC Convergence** | 20 | `>= 10.0` | **19** *(Respects `.aidoc/stack-policy.yaml` `red` gate, keeps `ports/cache.py` stdlib-only, wires Stage Valkey ACL + OTLP cleanly via `platform-stage-ops`)* | **17** *(No stack-policy edit needed, but leaves provisioned `stage-valkey-cache` idle)* | **9** *(FAILS floor: violates ADR-01 Postgres spine)* |
| **4. Developer & Agent Experience (DX)** | 15 | `>= 7.5` | **14** *(Instant L1 read-after-write, typed `memory_types` filtering, `memory_distill`, `memory_recent_episodes`, atomic supersede, true `relevance_score`)* | **10** *(Still omits instant session recall or forces slow synchronous LLM writes)* | **11** *(Diverges from existing MCP contract)* |
| **5. Performance & Token/Resource Economy** | 15 | `>= 7.5` | **14** *(Pooled `httpx`, `<5ms` embedding/L1/L2 cache hits, expression index on `episode_id`, async `memory_usage_stats` sidecar, `0` SSE CPU spin)* | **7** *(FAILS floor: repeated LiteLLM embedding HTTP hops and DB scan/write contention remain)* | **11** *(Adds extra network serialization hop)* |
| **TOTAL SCORE** | **100** | `>= 80` | **94 / 100 (READY)** | **72 / 100 (SHIP-WITH-FIXES)** | **55 / 100 (BLOCKER)** |

---

## 5. Phased Implementation Blueprint

### Phase 1: P0 Memory Type Integration, Distillation Routing, Ranking & Index Hygiene (TASK-1)

**Target Repo / CHG / Paperclip / Tier:** `platform-engramory` · `CHG-014` (`SDD2C`) · `pc-task-1451` · `yellow`

1. **Fix Distillation Model Routing & Eliminate Redundant Embedding Write (`G5`, `G9`):**
   - In `src/engramory/workers/distillation.py`, separate `distiller_tag` (`"reflect-v1"`, stored in `provenance["distiller"]`) from the config-driven Infiro/LiteLLM chat model name resolved via `brain_cfg.get("distiller_model") or os.getenv("ENGRAMORY_DISTILLER_MODEL") or os.getenv("ENGRAMORY_CHAT_MODEL") or "chat"` — never hardcoding `"reflect-v1"` or `:free` routes in code so 24×7 distillation can use any configured Infiro route.
   - Strip optional Markdown code fences (` ```json ... ``` `) in `_synthesize_with_llm`; emit `logger.debug` when `llm.chat` is absent on a test stub and `logger.warning(...)` (plus OTLP fallback counter) on HTTP/JSON parse failures; ensure `LiteLLMAdapter.chat()` treats `"default"`/`"chat"` consistently.
   - Remove the redundant `vector.upsert(...)` call after `repo.upsert_memory(memory, embedding=...)` when `isinstance(vector, PgVectorAdapter)` (passing `vector` only for non-Postgres external vector backends) so each batch writes Postgres once instead of twice.
2. **Expose Memory Types, True Relevance Scores & Atomic Supersession to Agents (`G2`, `G3`):**
   - Add `memory_type: str = "episodic"`, `relevance_score: float = 0.0`, and `confidence: float = 0.5` with backward-compatible defaults on `MemoryHit` (`src/engramory/access/surface.py`) so existing positional/keyword callers do not break; populate `MemoryHit.score` with the computed hybrid relevance (updating `tests/unit/test_cli_and_surface_coverage.py` assertions atomically) while surfacing `confidence` and `memory_type` explicitly in `MemoryHit` and MCP JSON responses.
   - Add optional `memory_types: Sequence[str] | None = None` filtering (validated against `MEMORY_TYPES`) to `Repository.get_memories()`, `AccessSurface.memory_search()`, MCP `memory_search` schema (`src/engramory/mcp/server.py`), and `engramory memory search` (`src/engramory/cli.py`).
   - Add optional `type_hint: str | None = None` metadata support in `AccessSurface.memory_add` / MCP `memory_add` as a non-authoritative hint passed to `reflect()`.
   - Implement atomic supersession: add `memory_supersede` (`AccessSurface` + `KNOWN_ACTIONS` + MCP `memory_supersede`) and honor `superseded_by` in `MemoryCore.forget()` (`src/engramory/core/memory.py`) with strict `tenant_id` ownership checks — keeping `new_memory.supersedes = old_memory_id` (never writing `winner_id` or `superseded_by` into the retired row's `supersedes` column).
3. **Integrate Confidence, Trust & Type-Differentiated Recency Decay into Retrieval Ranking (`G6`):**
   - Update `Repository.get_memories` `ORDER BY` expression (`src/engramory/core/repository.py`) to compute a bounded composite score combining vector cosine similarity (`vector_sim`), `ts_rank_cd` lexical rank, substring match boost, `confidence` weight (`0.15 * confidence`), `source_trust` prior (`human > tool > agent`), and **type-differentiated recency decay** over `valid_from` (stronger recency decay for `episodic` memories vs. near-zero age decay and higher `confidence`/`source_trust` protection for durable `semantic` facts and `procedural` skills/playbooks) — returning the computed `relevance_score` alongside `confidence`.
4. **Fix Consolidation Partitioning & `supersedes` Lineage (`G8`):**
   - Update `Repository.consolidate_memories()` (`src/engramory/core/repository.py`) `PARTITION BY` to include `type` and `coalesce(provenance->>'brain_variant', 'default')` so A/B `brain_variant` memories and `semantic` vs. `procedural` rows never collide.
   - Fix the inverted `supersedes` update so losers (`rn > 1`) transition to `status = 'superseded'`, `valid_to = now()` with `provenance = jsonb_set(provenance, '{superseded_by_winner}', to_jsonb(r.winner_id::text))` rather than overwriting `Memory.supersedes` backwards.
5. **Migration `0014` (`episode_id` Index, Variant Uniqueness, `memory_usage_stats` & `distillation_leases`) + Atomic SDD/Docs (`G10`, `G11`, `G12`):**
   - Author reversible `db/migrations/0014_episode_index_and_usage_stats.sql` and `db/migrations/down/0014_episode_index_and_usage_stats.sql` (executed as `stage_bootstrap`/`BYPASSRLS` migrator role, matching `0013` and `tofu/stage-config-management/main.tf`):
     - `CREATE INDEX IF NOT EXISTS idx_memories_tenant_agent_episode_id ON memories (tenant_id, agent_id, (provenance->>'episode_id')) WHERE provenance ? 'episode_id';`
     - `CREATE UNIQUE INDEX IF NOT EXISTS uq_memories_episode_variant ON memories (tenant_id, agent_id, (provenance->>'episode_id'), coalesce(provenance->>'brain_variant', 'default')) WHERE provenance ? 'episode_id' AND valid_to IS NULL;` (deduping any pre-existing live duplicates first before index creation).
     - Create `memory_usage_stats (tenant_id TEXT NOT NULL, memory_id UUID NOT NULL REFERENCES memories(id) ON DELETE CASCADE, retrieval_count INTEGER NOT NULL DEFAULT 0, last_retrieved_at TIMESTAMPTZ, PRIMARY KEY (tenant_id, memory_id))`, backfill from `memories` **before** enabling `FORCE ROW LEVEL SECURITY`, create **both** `p_memory_usage_stats_tenant_isolation` (`PUBLIC`) and `p_memory_usage_stats_worker_sweep` (`engramory_worker`) policies, and grant `SELECT, INSERT, UPDATE, DELETE` to `engramory_app`/`engramory_worker`.
     - Create `distillation_leases (tenant_id TEXT NOT NULL, agent_id TEXT NOT NULL, owner_id TEXT NOT NULL, expires_at TIMESTAMPTZ NOT NULL, PRIMARY KEY (tenant_id, agent_id))` with `FORCE ROW LEVEL SECURITY`, dual `p_distillation_leases_tenant_isolation` (`PUBLIC`) + `p_distillation_leases_worker_sweep` (`engramory_worker`) policies, and `SELECT, INSERT, UPDATE, DELETE` grants for `engramory_app`/`engramory_worker` (used as DB lease fallback in `TASK-3` when Valkey is absent).
   - Update `docs/sdd/` (`EARS-01`, `SPEC-01..04`, `TDD-*`, `IPLAN-00_index.yaml`) and `watched_paths` docs (`docs/ARCHITECTURE.md`, `docs/CORES.md`) + `last_verified` atomically.
6. **Phase 1 Verification:** Unit + real PG18 migration/integration tests (including non-owner `engramory_app`/`engramory_worker` RLS tests) proving `reflect()` classifies `semantic`/`procedural`/`episodic`, `memory_search(memory_types=...)` filters & preserves `MemoryHit` backward compatibility, higher-`confidence`/`human`-trust memories outrank equal-similarity noise, `consolidate_memories` preserves distinct `brain_variant` and `type` rows without `supersedes` inversion, and `EXPLAIN` uses `idx_memories_tenant_agent_episode_id`.

---

### Phase 2: Near-Real-Time Valkey Memory Cache & L1 Working-Memory Buffer (TASK-2)

**Target Repo / CHG / Paperclip / Tier:** `platform-engramory` · `CHG-015` (`SDD2C`) · `pc-task-1452` · `red` *(Operator `approval-gate` required for `.aidoc/stack-policy.yaml` `redis>=5.2.0` allowlist)*

1. **Stack-Policy Approval & Dependency Wiring (`G15`):**
   - Add `redis>=5.2.0` (MIT license; matches `platform-paperclip` and `platform-security`) to `.aidoc/stack-policy.yaml` and `pyproject.toml`, and regenerate `uv.lock`. Keep `src/engramory/ports/cache.py` strictly stdlib-only.
2. **Extend `CachePort`, Implement `ValkeyCacheAdapter` & Pool `LiteLLMAdapter` (`G12`, `G15`):**
   - Extend `CachePort` (`src/engramory/ports/cache.py`) with `mget`, `incr`, `set_nx`, `lpush_capped`, `lrange`, `expire`, `pipeline` / sliding-window helpers, and `ping`, keeping `get`/`set`/`delete` backward-compatible.
   - Implement `src/engramory/adapters/dev/cache_valkey.py` (`ValkeyCacheAdapter`) using `redis.asyncio` with `ENGRAMORY_CACHE_URL` (supporting ACL user/pass + TLS `rediss://`), connection pool bounds, `<= 150ms` socket timeout, canonicalized/SHA-256-hashed key segments (preventing `:` delimiter collisions), `eng:` key prefixing, and **fail-open** exception handling (log warning + fallback to Postgres/LiteLLM if Valkey is unreachable).
   - Wire `cache: CachePort | None = None` and `events: EventsPort | None = None` into `AdapterSet` (`src/engramory/adapters/factory.py`), `AccessSurface.__init__`, `MemoryCore`, `McpServer`, `workers/runner.py`, `_cmd_mcp_serve`, `_cmd_worker_start`, and `_run_with_surface` (`src/engramory/cli.py`).
   - Replace synchronous `urllib.request.urlopen` in `src/engramory/adapters/dev/llm_litellm.py` with lazy per-event-loop `httpx.AsyncClient` instances (matching `Repository._pools` lifecycle), wire `llm.aclose()` into `_close_adapters()` (`cli.py`) and `runner.py` cleanup, and update tests that patch `urllib.request.urlopen` (`tests/unit/test_llm_litellm.py`, `tests/unit/test_cli_and_surface_coverage.py`, `tests/security/test_wave_p3_verification_perf_sdd.py`) atomically.
3. **Tier 1 — L1 Hot Working-Memory Buffer & Immediate Read-After-Write (`G1`):**
   - On `AccessSurface.memory_add` and `memory_ingest_event`, after durable Postgres `add_episode` succeeds, push a scoped JSON item (`episode_id`, `tenant_id`, `agent_id`, `project_id`, `domain_id`, `scope`, `brain_variant`, `specializations`, `kind`, `content_raw`, `ts`, `session_id`, `type_hint`) into Valkey `eng:l1:{key_hash(tenant, agent)}` (and `eng:l1:sess:{key_hash(tenant, agent, session_id)}` when `session_id` is supplied, recording the session key inside a bounded per-`(tenant, agent)` index set `eng:l1:sessidx:{key_hash(tenant, agent)}` with TTL `7200s`), capped at `100` items, and publish a sanitized wake-up signal to `EventsPort` (`engramory.reflect.wake.{tenant_tok}.{agent_tok}` where tokens are safe `[a-zA-Z0-9_-]` or short hashes, never raw `.`/`*`/`>`).
   - In `AccessSurface.memory_search(..., include_recent_l1: bool = True)`, merge matching unreflected L1 items from Valkey **strictly filtered** by `tenant_id`, `agent_id`, `project_id`, `domain_id`, `granted_levels`, `brain_variant`, `specialization`, and gated on `memory_types is None or "episodic" in memory_types` (falling back to recent Postgres `episodes` if cache is cold, deduplicating any episode already reflected in L2 `memories`). Assign synthetic `retrieval_id=f"ep-ret:{episode_id}"` on L1 hits and explicitly reject `ep-ret:` IDs in `AccessSurface.memory_feedback` / `Repository.record_feedback` with `ValidationError`.
   - Add MCP tool `memory_recent_episodes` (`KNOWN_ACTIONS`) so agents can explicitly inspect recent L1 session/working memory, and purge `eng:l1:{key_hash(tenant, agent)}` plus all session keys enumerated from `eng:l1:sessidx:{key_hash(tenant, agent)}` (without `SCAN`) inside `AccessSurface.agent_space_offboard`.
4. **Tier 2 — Query Embedding Cache (`G12`, `G15`):**
   - Cache normalized query embeddings at `eng:emb:{embed_model}:{sha256(normalized_query)}` as packed `float32[1536]` bytes (`6144` bytes + TTL `21600s`) inside `AccessSurface.memory_search` / `knowledge_search` before calling `LLMPort.embed()`.
5. **Tier 3 — Nonce-Initialized Epoch-Invalidated L2/L0 Read Cache & L3 Profile Cache (`G15`):**
   - Maintain monotonic integer epochs at `eng:epoch:{key_hash(tenant, scope)}` (`agent`, `project`, `domain`, `space`, `kb`) fetched via pipelined `MGET`. **Never default missing epochs to `0`:** initialize absent epoch keys atomically via `SET ... NX` with a non-repeating nanosecond/random integer nonce (`time.time_ns()`) so Valkey LRU eviction (`allkeys-lru`) or restart can never resurrect earlier cached responses after `memory_forget` or `harmful` quarantine.
   - Embed the epoch tuple plus full isolation dimensions (`tenant_id`, `granted_levels`, `agent_id`, `project_id`, `domain_id`, `memory_types`, `brain_variant`, `specialization`, `modality`, `expand_graph`, `graph_depth`, normalized query hash, `k`) into cached `get_memories` / `knowledge_search` pre-budget candidate keys (`TTL 120s`), always running `authorize()`, `_enforce_domain_boundary()`, and `audit_records` before any cache read.
   - Atomically `INCR` the affected `eng:epoch:*` keys from **all** mutators (`AccessSurface` `memory_add`/`memory_promote`/`memory_forget`/`memory_supersede`/`memory_feedback`/`agent_brain_import`/`agent_space_offboard`/`knowledge_ingest*`/`knowledge_sync_git`/`docs_ingest_runbook`/`sdd_ingest`, `MemoryCore`, AND `workers/distillation.py` `reflect`/`consolidate`).
   - Cache `agent_profiles` at `eng:prof:{key_hash(tenant, agent)}` (`TTL 300s`), still running `_decide()` + `_enforce_domain_boundary()` on hits, and deleting explicitly on `agent_profile_upsert`, `agent_brain_import`, and `agent_space_offboard`.
6. **Phase 2 Verification:** Unit + integration tests against live Valkey verifying: (a) `memory_add` -> `memory_search` returns scoped L1 item `< 20ms` without leaking across projects/domains/variants/offboarded agents, (b) duplicate `memory_search` reuses cached 1536d embedding with `0` extra `LLMPort.embed` calls, (c) `memory_forget`, `harmful` feedback, `reflect`, and Valkey LRU eviction never resurrect stale L2 hits, (d) `authorize()` denial and `audit_records` still run on warm cache hits, and (e) killing Valkey degrades cleanly without failing calls. Update `docs/ARCHITECTURE.md` + `last_verified` atomically.

---

### Phase 3: L2 GraphRAG Wiring, Multi-Worker Concurrency Safety & Async Retrieval Telemetry (TASK-3)

**Target Repo / CHG / Paperclip / Tier:** `platform-engramory` · `CHG-016` (`SDD2C`) · `pc-task-1453` · `yellow`

1. **Wire Scope-Isolated L2 Distilled Memory into GraphRAG (`G7`):**
   - During `reflect()` (`src/engramory/workers/distillation.py`), upsert a `MEMORY` `GraphEntity` (`id=memory_id`, carrying `tenant_id`, `agent_id`, `project_id`, `domain_id`, `scope`, `memory_type`) and `DERIVED_FROM` / `REFERENCES` `GraphRelation` edges linking each distilled memory to its source `project`/`doc_id`/`origin.plan_id`/`origin.chg_id` entities — upserting `stub: true` target `GraphEntity` placeholders (or verifying existence) prior to `upsert_graph_relation` so `graph_relations` FKs (`0007_graph_entities_canonical.sql:31-32`) never fail when `sdd_ingest` has not yet run.
   - **Prevent Cross-Agent Private Graph Leaks, SDD Blast-Radius Pollution & Reconciliation Wipes:** Restrict `MEMORY` `GraphEntity` projection to shared scopes (`scope IN ('project', 'domain', 'space')`) AND enforce `scope <> 'agent' OR agent_id = $agent_id` in both `_graph_node_visibility_where` (`src/engramory/core/repository.py`) and `_cypher_node_scope_clause` (`src/engramory/adapters/dev/graph_neo4j.py`), exclude `entity_type = 'MEMORY'` from `context_slice` / `blast_radius` SDD traversals, and exclude `'MEMORY'` / `:MEMORY` from `Repository.purge_stale_graph_entities` (`repository.py:2507`) and `Neo4jGraphAdapter.purge_stale_nodes` (`graph_neo4j.py:512`) so `sdd_ingest(reconcile=True)` never wipes memory graph nodes.
   - Update `AccessSurface.memory_search(expand_graph=True)` to query `id=memory.id` (matching entity `id`) and provenance entity anchors, and wire **incremental** per-batch `GraphPort` projection inside `workers/runner.py` (reserving full `reproject_all` for periodic/manual DR reconciliation rather than every worker tick).
2. **NATS Event-Driven Distillation & PgBouncer-Safe Multi-Worker Leases (`G4`, `G11`):**
   - Add a persistent concurrent push/pull JetStream listener task in `workers/runner.py` subscribed to `engramory.reflect.wake.>` (debounced per `(tenant_id, agent_id)` over a `2s` coalesce window) that wakes the worker loop's `asyncio.Event` immediately rather than waiting for `ENGRAMORY_REFLECT_INTERVAL_SEC`.
   - Replace long-held DB transaction locks across slow LLM calls with a short-TTL distributed lease in Valkey (`SET eng:lock:reflect:{key_hash(tenant, agent)} {worker_id} NX EX 120`, renewed/released on completion) paired with a PostgreSQL `distillation_leases` fallback table (`expires_at`) when Valkey is absent — keeping `pg_try_advisory_xact_lock(hashtextextended(..., 0))` strictly inside short DB write/consolidation transactions so PgBouncer `pool_mode = transaction` (`max_db_connections = 20`) is never pinned across `30s` LLM HTTP calls.
   - Add self-scoped, Valkey-rate-limited `memory_distill` MCP tool (`TargetScope(tenant_id=ctx.tenant_id, scope="agent")`, `agent_id=ctx.agent_id`, `KNOWN_ACTIONS`) with per-agent cooldown.
3. **Decouple Read-Path Telemetry Writes (`G12`):**
   - Refactor `AccessSurface.memory_search` + `Repository.log_retrievals`: mint deterministic UUIDv7 `retrieval_id`s in-process and push retrieval events to an async bounded batch flusher (`asyncio.Queue` / Valkey Stream drained every `2s` or `64` items via batch `INSERT INTO memory_retrievals` + aggregated `UPSERT INTO memory_usage_stats`), eliminating per-search `UPDATE memories` row locks and MVCC dead-tuple bloat.
   - Implement flush-before-read in `Repository.record_feedback` (if `retrieval_id` is still buffered in-process or in Valkey, flush pending batch before applying `FOR UPDATE` confidence update) so `memory_feedback` never returns `KeyError` on immediate follow-up calls.
4. **Phase 3 Verification:** Multi-worker concurrency test (2 concurrent worker loops against PG18 verify zero duplicate memories/LLM calls under transaction pooling), NATS wake-up latency test, scope-isolated `expand_graph=True` L2 memory GraphRAG test (verifying peer agents cannot see private `agent`-scoped `MEMORY` nodes and `sdd_blast_radius` excludes `MEMORY` nodes), and immediate `memory_search` -> `memory_feedback` consistency test.

---

### Phase 4: 24x7 Production Hardening — SSE Scalability, Retention, Rate Limits & OTLP (TASK-4)

**Target Repo / CHG / Paperclip / Tier:** `platform-engramory` · `CHG-017` (`SDD2C`) · `pc-task-1454` · `yellow`

1. **Eliminate SSE Busy-Loop & Secure Cross-Replica Session Relay (`G13`):**
   - Refactor `sse_endpoint` (`src/engramory/mcp/server.py`) to await `queue.get()` / `shutdown_ev.wait()` with a `15s` keepalive comment (`: keepalive\n\n`) instead of recreating two `asyncio.Task`s every `0.1s` (eliminating `20` idle task allocations/sec per connected agent).
   - Add `ENGRAMORY_MAX_SSE_SESSIONS` (default `256`) and idle timeout eviction returning `HTTP 503` when saturated. For optional multi-replica Valkey Pub/Sub session relay (`eng:sse:{session_id}`), store a TTL-bounded metadata record `eng:sse:meta:{session_id}` (`tenant_id`, `agent_id`) in Valkey so **every** replica's `POST /messages?session_id=...` validates caller ownership before publishing.
2. **FK-Safe Database Retention & Archival Hygiene (`G14`):**
   - Author reversible `db/migrations/0015_retention_and_audit_hygiene.sql` (+ `down/0015_*.sql`) adding `idx_memories_tenant_superseded_valid_to` on `memories (tenant_id, valid_to) WHERE status = 'superseded'` and `idx_memory_retrievals_tenant_retrieved_at` on `memory_retrievals (tenant_id, retrieved_at)` (`idx_episodes_tenant` already exists), plus updating `memories.supersedes` FK to `ON DELETE SET NULL` (or clearing predecessor pointers transactionally during retention).
   - Add a configurable, safe-default worker retention pass (`ENGRAMORY_EPISODE_RETENTION_DAYS`, `ENGRAMORY_RETRIEVAL_RETENTION_DAYS`, `ENGRAMORY_SUPERSEDED_RETENTION_DAYS`) in bounded batches (`LIMIT 1000`) that prunes only: (a) `episodes` reflected across **all** active `brain_config` variants for that agent and older than the `learning_health` lookback window, (b) unrated old `memory_retrievals`, and (c) long-superseded `memories` **not** referenced by retained `memory_retrievals` (prioritizing `episodic` decay/expiry while protecting active/durable `semantic` and `procedural` memories from aggressive age-based expiry and never pruning `audit_records` within compliance windows).
3. **Per-Tenant Rate Limiting, Circuit Breakers & OTLP Observability (`G14`):**
   - Add a Valkey sliding-window rate limiter per `(tenant_id, agent_id, action_group)` using standard `MULTI/EXEC` sorted-set pipelines (`ZREMRANGEBYSCORE` + `ZCARD` + `ZADD` + `PEXPIRE`, requiring zero Lua/@scripting so `-@dangerous` stays intact on Stage Valkey ACLs), returning JSON-RPC `-32029` / HTTP `429` with `Retry-After` on abuse.
   - Add lightweight failure-threshold circuit breakers around `LiteLLMAdapter` and `Neo4jGraphAdapter` so upstream LLM/graph stalls degrade to lexical PG retrieval within `< 200ms` instead of exhausting `psycopg_pool` connections.
   - Emit OTLP/HTTP JSON metrics and spans (`POST ${OTEL_EXPORTER_OTLP_ENDPOINT}/v1/{metrics,traces}` when `OTEL_ENABLED=true`) using existing `httpx` + stdlib (**zero new Python dependencies** under `.aidoc/stack-policy.yaml`) for cache hit/miss ratios, query-embedding cache savings, distillation fallback count, worker pass duration, SSE active sessions, and DB pool utilization; update `/health` to report `valkey` status alongside `postgres`, `neo4j`, and `nats`; add `DOC-FM-000` frontmatter if editing `docs/OBSERVABILITY.md`.
4. **24x7 Soak & Load Verification:** Add `tests/perf/test_24x7_load.py` exercising concurrent MCP `memory_add` / `memory_search` / `memory_feedback`, cross-replica SSE session ownership, idle SSE connections, worker sweeps, and Valkey outage failover.

---

### Phase 5: Stage EaC Wiring, Valkey ACL Provisioning & Live 24x7 Cutover Verification (TASK-5)

**Target Repo / CHG / Paperclip / Tier:** `platform-stage-ops` · `DIR2C` · `pc-task-1455` · `red` *(modifies shared `stage-valkey-cache` ACL, OpenBao runtime secrets, NATS streams/ACLs, `manifest.tsv`, and `tofu/stage-config-management/main.tf`)*

1. **Provision Declarative Stage Valkey ACL, Capacity Check & OpenBao Secret (`G15`):**
   - Add declarative Valkey ACL convergence (e.g., `stacks/platform-data/config/valkey-acls.json` + pure-stdlib convergence in `host/bin/platform-valkey-acl-converge.py` or `stacks/platform-openbao/scripts/ceremony-plat065-engramory.sh` + `host/secrets/manifest.tsv`) provisioning least-privilege user `engramory` in `valkey-cache-acl` scoped strictly to `~eng:* &eng:* +@read +@write +@list +@hash +@sortedset +@pubsub +@transaction +select +hello +client|setinfo +del +unlink +ping +info -@dangerous` (allowing `/3` DB selection, `MULTI/EXEC` rate-limit pipelines, and `eng:*` key/channel access while keeping `@dangerous` blocked).
   - Review `stacks/platform-data/config/valkey-cache.conf` `maxmemory 512mb` shared headroom alongside `platform-paperclip` and `platform-security`, bumping `maxmemory` if needed to accommodate 1536d embedding vectors (`6144` bytes each) + L1 working buffers.
   - Inject `ENGRAMORY_CACHE_URL` (`redis://engramory:<password>@valkey-cache:6379/3`) into OpenBao `kv/stage/engramory/runtime` -> `/dev/shm/openbao-env.sh`.
2. **Update Stage `platform-engramory` Compose, NATS Streams/ACLs, Systemd & Tofu Convergence (`G5`, `G11`, `G14`, `G16`):**
   - Add `engramory.reflect.wake.>` to `stacks/platform-data/config/nats-acls.json` and declare `ENGRAMORY_WAKE` stream (`engramory.reflect.wake.>`, `WorkQueuePolicy` / short retention) in `stacks/platform-data/config/nats-streams.json`.
   - Update `stacks/platform-engramory/compose.yaml` with config-driven Infiro routing (`ENGRAMORY_DISTILLER_MODEL=${ENGRAMORY_DISTILLER_MODEL:-chat}` and `ENGRAMORY_CHAT_MODEL=${ENGRAMORY_CHAT_MODEL:-chat}`, **not hardcoded to `:free` `tier-fast:api`** — exact Infiro route alias to be defined later in Infiro/Stage runtime config), `ENGRAMORY_REFLECT_INTERVAL_SEC=60`, `OTEL_ENABLED=true`, and `ENGRAMORY_MAX_SSE_SESSIONS=256`; add `host/systemd/platform-stack@platform-engramory.service.d/order.conf` (`After=platform-stack@platform-data.service`); sync `stacks/platform-engramory/db/migrations/0014..0015` + `manifest.tsv`; update `tofu/stage-config-management/main.tf` (`engramory_030_convergence` triggers + migration loop), `inventory/image-provenance.tsv`, and digest-pinned test assertions across `tests/test_stage_ops_engramory.py`, `tests/test_stage_ops_inventory.py`, and `tests/test_stage_ops_paperclip.py` with immutable `sha-<short>@sha256:...` images built from `platform-engramory` `gitea/dev` HEAD.
3. **Post-Deploy Live Stage Verification:**
   - Verify `https://engramory.int.aiops-flow.io/health` reports `postgres`, `neo4j`, `nats`, and `valkey` healthy.
   - Verify end-to-end live flow: `memory_add` -> immediate `memory_search` returns L1 hit `< 20ms` -> NATS-triggered `engramory-worker` distills via the configured Infiro route into `semantic`/`procedural` L2 rows -> warm cache search `< 15ms` -> `memory_forget` invalidates epoch immediately -> `memory_feedback` updates confidence cleanly -> OTLP spans/metrics visible.

---

## 6. Rollback Strategy & Approval Gates

- **Two-Way Door Application & Schema Waves (`TASK-1`, `TASK-3`, `TASK-4`):** Every feature ships on an isolated branch off `gitea/dev` with paired `db/migrations/down/0014_*.sql` and `0015_*.sql` rollback scripts, feature-flag toggles (`ENGRAMORY_CACHE_ENABLED=false` disables Valkey path instantly), and `pgBackRest` pre-flight snapshot on Stage.
- **Approval-Gate Boundaries (`TASK-2`, `TASK-5`):**
  - `TASK-2` requires explicit `red`-tier Human Gate approval in Paperclip before modifying `.aidoc/stack-policy.yaml` (`redis>=5.2.0`).
  - `TASK-5` executes strictly through `platform-stage-ops` (`task review` + `task autoship` -> `deploy-stage.yml`) under `red`-tier Human Gate approval for shared `stage-valkey-cache` ACLs and OpenBao secret updates.

---

## Task convergence

> Validated by `check_plan.py --v2`: every task carries a canonical 64-hex `SHA-256`, 4-pillar scores (`0.0`–`5.0`), and status in `LOCKED | FIX | STALE | PROBE | REDESIGN`. `LOCKED` requires `Total >= 16.0`, every pillar `>= 2.5`, non-zero 64-hex hash, and an independent review pass.

| Task ID | SHA-256 | P1 | P2 | P3 | P4 | Total | Status |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |
| TASK-1 | `d1e8a4dff54023a7eb5f936e1fa634494c2cdc4824e1fba164073d1c9548231a` | 4.9 | 4.8 | 4.8 | 4.8 | 19.3 | LOCKED |
| TASK-2 | `02749a2a4260ee389559acbb7ddfb1ddf5f3cb628c6642068802a892bfc1283b` | 4.8 | 4.8 | 4.9 | 4.8 | 19.3 | LOCKED |
| TASK-3 | `b5d8e050f882e4c2b643ea0d1bfec7bc0d2e5188ae5f94978530f3ac3be2cebe` | 4.8 | 4.7 | 4.7 | 4.8 | 19.0 | LOCKED |
| TASK-4 | `48f319f7214df802aca354c61a4e22b8c11c2f867f758a5ee056b70846157b89` | 4.7 | 4.8 | 4.7 | 4.8 | 19.0 | LOCKED |
| TASK-5 | `46b082b529bc6b3ca09444af7d18bb93c6d8217d9e8b8624e9124d685993ee4c` | 4.8 | 4.7 | 4.6 | 4.8 | 18.9 | LOCKED |

---

## Claim ledger

| # | Claim | Symbol | Citation |
|---|---|---|---|
| 1 | `CachePort` is defined as an interface with `get`, `set`, and `delete`, with no shipped Valkey/Redis adapter in dev or stage | `class CachePort(Protocol):` | `src/engramory/ports/cache.py:13` |
| 2 | `AdapterSet` wires `vector`, `llm`, `graph`, `events`, and `storage`, omitting any `cache` field | `class AdapterSet:` | `src/engramory/adapters/factory.py:26` |
| 3 | `AccessSurface.memory_add` persists raw input only to L1 `episodes` via `add_episode` | `async def memory_add(` | `src/engramory/access/surface.py:638` |
| 4 | `AccessSurface.memory_search` queries L2 `memories` (`get_memories`) and optional L0 `kb_sections`, never L1 `episodes` | `async def memory_search(` | `src/engramory/access/surface.py:376` |
| 5 | `MemoryHit` omits any `memory_type` or query `relevance_score` field | `class MemoryHit:` | `src/engramory/access/surface.py:208` |
| 6 | `AccessSurface.memory_search` passes `memory.confidence` as `MemoryHit.score` | `kept.append((memory.id, memory.summary, memory.confidence, prov, tokens))` | `src/engramory/access/surface.py:446` |
| 7 | `MemoryCore.forget` discards `superseded_by` without passing it to `retire_memory` | `del superseded_by` | `src/engramory/core/memory.py:199` |
| 8 | MCP `memory_search` tool schema defines no `memory_types` filter parameter | `"name": "memory_search",` | `src/engramory/mcp/server.py:95` |
| 9 | MCP `memory_forget` exposes only `memory_id` and `reason`, with no `superseded_by` parameter | `"name": "memory_forget",` | `src/engramory/mcp/server.py:247` |
| 10 | `reflect()` defaults `eff_distiller` to `"reflect-v1"` when `distiller_model` is unset in `brain_config` | `).strip() or "reflect-v1"` | `src/engramory/workers/distillation.py:192` |
| 11 | `_synthesize_with_llm` forwards `distiller_model` directly to `llm.chat()` and swallows exceptions at `DEBUG` level | `raw = await chat_fn(messages=messages, model=distiller_model)` | `src/engramory/workers/distillation.py:66` |
| 12 | Failed LLM distillation falls back verbatim to `episode.content_raw` with `distilled_type = "episodic"` | `distilled_type = "episodic"` | `src/engramory/workers/distillation.py:231` |
| 13 | `reflect()` persists `embedding` via `repo.upsert_memory` and immediately calls `vector.upsert` on the same row | `memory_id = await repo.upsert_memory(` | `src/engramory/workers/distillation.py:323` |
| 14 | `LiteLLMAdapter.chat` maps only `model == "chat"` to `_default_chat_model` and sends all other names verbatim | `chosen_model = self._default_chat_model if model == "chat" else model` | `src/engramory/adapters/dev/llm_litellm.py:163` |
| 15 | Local `config/litellm.config.yaml` defines only `chat` and `embed` (no `reflect-v1`) | `- model_name: chat` | `config/litellm.config.yaml:5` |
| 16 | `LiteLLMAdapter._sync_request` opens a fresh `urllib.request.urlopen` connection per request without pooling | `with urllib.request.urlopen(` | `src/engramory/adapters/dev/llm_litellm.py:96` |
| 17 | `Repository.get_memories` accepts no `memory_types` filter parameter | `async def get_memories(` | `src/engramory/core/repository.py:1303` |
| 18 | `Repository.get_memories` `ORDER BY` ranks by cosine distance + `ts_rank_cd` + `ILIKE` + `valid_from DESC` without `confidence` or `source_trust` | `ORDER BY` | `src/engramory/core/repository.py:1410` |
| 19 | `Repository.get_unreflected_episodes` filters `m.provenance->>'episode_id' = e.id::text` without an expression index in migrations `0001`–`0013` | `AND NOT EXISTS (` | `src/engramory/core/repository.py:1228` |
| 20 | `Repository.log_retrievals` runs `UPDATE memories SET retrieval_count = retrieval_count + 1` on every search batch | `UPDATE memories` | `src/engramory/core/repository.py:2209` |
| 21 | `Repository.consolidate_memories` partitions duplicates without `type` or `provenance->>'brain_variant'` | `FIRST_VALUE(id) OVER (` | `src/engramory/core/repository.py:3296` |
| 22 | `Repository.consolidate_memories` writes `r.winner_id` into the loser row's `supersedes` column | `supersedes = COALESCE(m.supersedes, r.winner_id)` | `src/engramory/core/repository.py:3320` |
| 23 | `AccessSurface.memory_search` expands graph neighbors by `id=memory.id` while `distillation.py` never writes `graph_entities` | `neighbors = await self._expand_neighbors_with_fallback(` | `src/engramory/access/surface.py:436` |
| 24 | `workers/runner.py` polls unreflected episodes on `interval` without transaction advisory locks or `graph_projection` calls | `targets = await repo.get_active_agents_with_unreflected_episodes(` | `src/engramory/workers/runner.py:216` |
| 25 | `reproject_all` is imported only by `cli.py` and never invoked by `workers/runner.py` | `async def reproject_all(` | `src/engramory/workers/graph_projection.py:68` |
| 26 | `sse_endpoint` stores `sessions` in a process-local dict without a max-session cap | `sessions[session_id] = (queue, owner)` | `src/engramory/mcp/server.py:1852` |
| 27 | `sse_endpoint` loops `asyncio.wait(..., timeout=0.1)` per connected SSE client | `timeout=0.1` | `src/engramory/mcp/server.py:1874` |
| 28 | `.aidoc/stack-policy.yaml` enforces `strict_allowlist: true`, gating new runtime packages such as `redis` | `strict_allowlist: true` | `.aidoc/stack-policy.yaml:28` |
| 29 | Both `platform-paperclip` and `platform-security` use `redis` Python client against Stage `valkey-cache` | `"redis>=5.2.0",` | `../platform-paperclip/pyproject.toml:14` |
| 30 | `platform-technology_stack` standardizes on `valkey:8-alpine` for ephemeral caching and rate-limit counters | `valkey:8-alpine` | `09-authoritative-platform-technology-stack.md:87` |
| 31 | Stage `stage-valkey-cache` requires ACL authentication configured via `aclfile /run/secrets/valkey-cache-acl` | `aclfile /run/secrets/valkey-cache-acl` | `stacks/platform-data/config/valkey-cache.conf:4` |
| 32 | Stage `compose.yaml` defaults `OTEL_ENABLED` to `false` on `engramory-mcp` | `OTEL_ENABLED=${OTEL_ENABLED:-false}` | `stacks/platform-engramory/compose.yaml:72` |
| 33 | Stage `compose.yaml` defaults `ENGRAMORY_REFLECT_INTERVAL_SEC` to `300` and sets no `ENGRAMORY_DISTILLER_MODEL` | `ENGRAMORY_REFLECT_INTERVAL_SEC=${ENGRAMORY_REFLECT_INTERVAL_SEC:-300}` | `stacks/platform-engramory/compose.yaml:112` |
| 34 | Stage LiteLLM routes models via `stacks/platform-litellm/litellm_config.yaml` (e.g. `tier-fast:api`, without `chat` or `reflect-v1`) | `- model_name: tier-fast:api` | `stacks/platform-litellm/litellm_config.yaml:26` |
| 35 | `NEW@pass2` `_graph_node_visibility_where` grants visibility by `project_id` without filtering `agent_id` or `scope <> 'agent'` | `def _graph_node_visibility_where(alias: str) -> str:` | `src/engramory/core/repository.py:262` |
| 36 | `NEW@pass2` `_cypher_node_scope_clause` grants Neo4j node visibility by `project_id` without excluding `scope = 'agent'` | `def _cypher_node_scope_clause(var: str) -> str:` | `src/engramory/adapters/dev/graph_neo4j.py:78` |
| 37 | `NEW@pass2` Stage PgBouncer uses `pool_mode = transaction` with `max_db_connections = 20`, making multi-second `xact_lock` unsafe | `pool_mode = transaction` | `stacks/platform-data/config/pgbouncer.ini:22` |
| 38 | `NEW@pass2` `memory_retrievals.memory_id` declares `ON DELETE NO ACTION`, blocking direct `DELETE FROM memories` retention | `memory_id    UUID NOT NULL REFERENCES memories(id),` | `db/migrations/0003_reconcile_contracts.sql:61` |
| 39 | `NEW@pass2` `memories.supersedes` declares `ON DELETE NO ACTION`, blocking direct `DELETE` of predecessor rows | `supersedes       UUID REFERENCES memories(id),` | `db/migrations/0001_init_memory.sql:65` |
| 40 | `NEW@pass2` Migration `0011` enables `FORCE ROW LEVEL SECURITY` with `p_*_tenant_isolation` and `p_*_worker_sweep` policies | `EXECUTE format('ALTER TABLE public.%I FORCE ROW LEVEL SECURITY', tbl);` | `db/migrations/0011_wave_p0_isolation_and_rls.sql:147` |
| 41 | `NEW@pass2` `valkey-cache.conf` sets `maxmemory 512mb` and `maxmemory-policy allkeys-lru` on shared `stage-valkey-cache` | `maxmemory-policy allkeys-lru` | `stacks/platform-data/config/valkey-cache.conf:7` |
| 42 | `NEW@pass2` `NatsEventsAdapter._validate_topic` permits `.`, `*`, and `>` in interpolated topics | `def _validate_topic(topic: str, op: str) -> None:` | `src/engramory/adapters/dev/events_nats.py:73` |
| 43 | `NEW@pass2` Stage `tofu/stage-config-management/main.tf` `engramory_030_convergence` explicitly enumerates migrations `0008`–`0013` | `resource "terraform_data" "engramory_030_convergence" {` | `tofu/stage-config-management/main.tf:1025` |
| 44 | `NEW@pass2` `Repository._conn` opens a short per-call `conn.transaction()`, releasing transaction locks immediately on exit | `async with conn.transaction():` | `src/engramory/core/repository.py:514` |
| 45 | `NEW@pass2` `run_worker_loop` accepts `llm`, `vector`, `events`, and `storage`, omitting `graph` and `cache` | `async def run_worker_loop(` | `src/engramory/workers/runner.py:101` |
| 46 | `NEW@pass3` `ingest_sdd_knowledge_graph` invokes `purge_stale_graph_entities` and `purge_stale_nodes` when `reconcile=True` | `purged = await repo.purge_stale_graph_entities(` | `src/engramory/core/kb_graph.py:725` |
| 47 | `NEW@pass3` `Repository.purge_stale_graph_entities` excludes only `DOCUMENT`, `SECTION`, `MEDIA_BLOB`, and `CONCEPT` (not `MEMORY`) | `AND entity_type NOT IN ('DOCUMENT', 'SECTION', 'MEDIA_BLOB', 'CONCEPT')` | `src/engramory/core/repository.py:2507` |
| 48 | `NEW@pass3` `Neo4jGraphAdapter.purge_stale_nodes` excludes only KB labels (`DOCUMENT`, `SECTION`, `MEDIA_BLOB`, `CONCEPT`), not `:MEMORY` | `where_clauses.insert(1, "NOT (n:DOCUMENT OR n:SECTION OR n:MEDIA_BLOB OR n:CONCEPT)")` | `src/engramory/adapters/dev/graph_neo4j.py:512` |
| 49 | `NEW@pass3` `graph_relations` enforces `FOREIGN KEY (tenant_id, dst_id) REFERENCES graph_entities (tenant_id, id) ON DELETE CASCADE` | `FOREIGN KEY (tenant_id, dst_id) REFERENCES graph_entities (tenant_id, id) ON DELETE CASCADE,` | `db/migrations/0007_graph_entities_canonical.sql:32` |

---

## Review log

### Pass 1 - 2026-12-05

- **Scope:** Initial Stage-1 draft of `PLAN-027` covering memory type integration, near-real-time 4-tier Valkey memory cache, 24x7 production readiness, and Stage EaC cutover (`TASK-1`–`TASK-5`).
- **Next:** Mint Stage Paperclip tasks (`pc-task-*`), link them into the plan, run `check_plan.py --v2 --hash-tasks --fix`, and dispatch Pass 2 (`independent`) fresh-context multi-lens review.

### Pass 2 - 2026-12-05 - independent

- **Reviewer:** Fresh-context subagent `3fcb9c3b-7c9c-46c6-99cc-560a8d1aa90c` (`Independent Multi-Lens Plan Reviewer`)
- **Selected Lenses:** Google (Design Doc & SRE Invariants), Anthropic (Agent/Tool Contracts & Evaluation Loop), AWS (Well-Architected Reliability, Least Privilege & EaC), Microsoft (STRIDE Threat Modeling & Backward-Compatible Contracts)
- **Findings Surfaced & Folded (Fold 2):** Verified all 34 initial citations accurate; surfaced **2 Critical** (`C1`, `C2`), **7 Major** (`M1`–`M7`), and **4 Medium** (`Med-1`–`Med-4`) gaps, all folded into `TASK-1`–`TASK-5` and `NEW@pass2` ledger rows `35`–`45`:
  1. `C1` (Cross-agent private graph leak): Restricted `MEMORY` `GraphEntity` projection to shared scopes (`project`/`domain`/`space`) and/or added `agent_id` scope predicates in `_graph_node_visibility_where` & `_cypher_node_scope_clause`, excluded `MEMORY` nodes from SDD `context_slice`/`blast_radius`, and aligned entity IDs (`memory_id`).
  2. `C2` (PgBouncer transaction pooling & advisory lock): Replaced long-held `pg_try_advisory_xact_lock` across slow LLM calls with Valkey NX EX TTL lease + `distillation_leases` DB fallback + partial unique `uq_memories_episode_variant` index (`0014`), reserving `pg_try_advisory_xact_lock(hashtextextended(..., 0))` strictly for short write/consolidation transactions.
  3. `M1` (`0014`/`0015` RLS & FK retention safety): Ordered `0014` `memory_usage_stats` backfill before `FORCE ROW LEVEL SECURITY` under `stage_bootstrap` with dual `tenant_isolation` + `worker_sweep` policies; made `0015` retention FK-safe (`ON DELETE CASCADE`/`SET NULL`, excluding `memory_retrievals`-referenced rows) and multi-variant / `learning_health` lookback aware.
  4. `M2` (L1 Valkey isolation): Added `tenant_id`, `agent_id`, `project_id`, `domain_id`, `scope`, `brain_variant`, `specializations`, and `"episodic"` type gating to Valkey L1 merge; purged `eng:l1:*` on `agent_space_offboard`; rejected `ep-ret:*` in `memory_feedback`.
  5. `M3` (Epoch eviction/mutator gaps): Replaced `0` epoch fallback with `SET NX` nanosecond/random nonces so LRU eviction never resurrects forgotten/quarantined rows; canonicalized/hashed key segments; extended invalidation to `workers/distillation.py`, `MemoryCore`, `agent_brain_import`, and all KB/runbook mutators; added `agent_id`/KB dimensions to `knowledge_search` cache keys and preserved authz checks on cached `AgentProfile`.
  6. `M4` (SSE relay auth & Valkey ACLs): Added `eng:sse:meta:{session_id}` principal check before cross-replica publish, added `&eng:*` + `+@sortedset` to `engramory` ACL, and specified `MULTI/EXEC` sorted-set rate limiting (zero Lua so `-@dangerous` stays intact).
  7. `M5` (NATS wake wiring): Wired `events` into `AccessSurface`/`McpServer`/`cli.py`, added concurrent JetStream wake listener in `runner.py`, sanitized wake subject tokens, and added `ENGRAMORY_WAKE` stream to `nats-streams.json`.
  8. `M6` (Backward compatibility): Added defaults on `MemoryHit`, updated `test_cli_and_surface_coverage.py` atomically, prevented `superseded_by` inversion, and specified per-loop `httpx.AsyncClient` + `llm.aclose()` + `urlopen` test updates in `TASK-2`.
  9. `M7` & `Med-1`–`Med-4`: Added full `platform-stage-ops` file manifest (`valkey-acls`, `ceremony-plat065-engramory.sh`, `valkey-cache.conf` headroom review, `manifest.tsv`, `tofu/stage-config-management/main.tf`, systemd `order.conf`, `image-provenance.tsv`), wired `graph`+`cache` into `runner.py` with incremental projection, added `DOC-FM-000` / `watched_paths` doc updates, rate-limited self-scoped `memory_distill`, and kept missing `.chat()` stub logs at `DEBUG`.
- **Next:** Re-run `check_plan.py --v2 --hash-tasks --fix` and dispatch final Pass 3 (`- independent`) convergence reviewer to verify Fold 2 before locking `TASK-1`–`TASK-5`.

### Pass 3 - 2026-12-05 - independent

- **Reviewer:** Fresh-context subagent `f862234f-8bc5-41fe-9c58-37c08d862e7f` (`Independent Final Convergence Plan Reviewer`)
- **Selected Lenses:** Google (Design Doc & SRE Invariants), Anthropic (Agent/Tool Contracts & Evaluation Loop), AWS (Well-Architected Reliability, Least Privilege & EaC), Microsoft (STRIDE Threat Modeling & Backward-Compatible Contracts)
- **Findings Surfaced & Folded (Fold 3):** Confirmed all 45 citations accurate and `M1`/`M3`/`M4`/`M5`/`M6`/`M7`/`Med-1`–`Med-4` resolved; surfaced **3 Major** and **2 Medium** residual gaps, all folded into `TASK-1`–`TASK-5` and `NEW@pass3` ledger rows `46`–`49`:
  1. `distillation_leases` DDL, grants, and dual RLS policies added explicitly to `0014` (`TASK-1.5`) and `TASK-5.2` Stage migration sync.
  2. `'MEMORY'` / `:MEMORY` exclusion added to `Repository.purge_stale_graph_entities` and `Neo4jGraphAdapter.purge_stale_nodes`, plus `stub: true` target entity upsert prior to `upsert_graph_relation` (`TASK-3.1`).
  3. `+select +@transaction +hello +client|setinfo +del +unlink` added to Stage `engramory` Valkey ACL (`TASK-5.1`) for `/3` DB selection and `MULTI/EXEC` rate-limit pipelines.
  4. `eng:l1:sessidx:{key_hash(tenant, agent)}` session index set added (`TASK-2.3`) so `agent_space_offboard` purges session L1 keys without `SCAN`.
  5. OTLP/HTTP JSON exporter specified via existing `httpx` + stdlib (`TASK-4.3`) to preserve `.aidoc/stack-policy.yaml` zero-new-dependency `yellow` scope.
- **Operator & Final Fold Confirmation (2026-12-06):** Operator reviewed Fold 3 and confirmed that 24x7 background distillation will use **any configured Infiro route** via `ENGRAMORY_DISTILLER_MODEL` (exact route configuration to be defined later, removing hardcoded `tier-fast:api` `:free` references), alongside type-differentiated decay/retention (`episodic` vs. durable `semantic`/`procedural`) and `PLAT-147` Stage test manifest alignment (`tests/test_stage_ops_{engramory,inventory,paperclip}.py`). Applied all refinements, re-ran `check_plan.py --v2 --hash-tasks --fix`, and locked `TASK-1`–`TASK-5`.

**Result:** ready — no further findings.
