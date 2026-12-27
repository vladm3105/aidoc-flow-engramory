---
id: runbook-engramory-valkey-cache-24x7
title: Engramory Valkey Cache, 24x7 Hardening & Rollback Operations Runbook
kind: runbook
domain: aidoc-flow-engramory
namespace: ns:platform
status: active
autonomy_tier: yellow
owner: platform-team
consumers:
  - aiops-harness
  - aidoc-flow-engramory
  - platform-stage-ops
  - aiops-dev
tags:
  - valkey
  - cache
  - 24x7
  - rate-limit
  - sse
  - rollback
triggers:
  cli_commands:
    - "engramory status"
    - "engramory mcp --transport sse"
    - "engramory worker reflect"
  mcp_tools:
    - "memory_recent_episodes"
    - "memory_supersede"
    - "memory_distill"
endpoints:
  host_loopback: "http://127.0.0.1:8005"
  container_gateway: "http://10.250.0.1:8005"
dependencies:
  - platform-security
  - platform-observability-monitoring
  - platform-stage-ops
watched_paths:
  - "src/engramory/adapters/factory.py"
  - "src/engramory/adapters/dev/cache_valkey.py"
  - "src/engramory/core/memory_cache.py"
  - "src/engramory/core/circuit_breaker.py"
  - "src/engramory/mcp/server.py"
  - "src/engramory/workers/runner.py"
  - "db/migrations/0014_episode_index_and_usage_stats.sql"
  - "db/migrations/0015_retention_and_audit_hygiene.sql"
last_verified: 2026-12-27
review_ttl_days: 90
---

# Engramory Valkey Cache, 24x7 Hardening & Rollback Operations Runbook

## 1. Valkey Cache Architecture & Kill-Switch (`ADR-12`)

Engramory pairs canonical PostgreSQL 18 storage (`ADR-01`) with `ValkeyCacheAdapter` (`redis.asyncio`, `<= 150ms` socket timeout) behind stdlib-only `CachePort` on `valkey-cache:6379` (DB `3` on Stage):

- **Tier 1 (L1 Working Memory):** Ring buffers `eng:l1:{h}` and `eng:l1:sess:{h}` (cap `100`, TTL `7200s`), indexed by `eng:l1:sessidx:{h}`, providing immediate read-after-write visibility via `memory_recent_episodes` with PostgreSQL `episodes` fallback on cold cache.
- **Tier 2 (Query Embeddings):** Raw `float32[1536]` cached query embeddings (`eng:emb:{h}`, `6144` bytes, TTL `21600s`).
- **Tier 3 (Epoch-Keyed Read & Profile Cache):** Nonce-initialized invalidation epochs (`eng:epoch:{h}`, TTL `86400s`) embedded in `eng:l2s:{h}` and `eng:l0k:{h}` (TTL `120s`), plus L3 agent profile cache `eng:prof:{h}` (TTL `300s`). Mutating operations atomically `INCR` the tenant epoch without `SCAN`/`DEL`.

### Fail-Open Kill-Switch Procedure

`ValkeyCacheAdapter` degrades fail-open on transport errors, immediately falling back to PostgreSQL, LiteLLM, and process-local rate windows. To force Valkey off across replicas via Stage EaC (`platform-stage-ops`):

1. Clear `ENGRAMORY_CACHE_URL=""` in runtime configuration (`compose.platform.yaml` wires `ENGRAMORY_CACHE_URL=${ENGRAMORY_CACHE_URL:-}` for both `mcp` and `worker`, and `src/engramory/adapters/factory.py` skips `ValkeyCacheAdapter` construction whenever it is blank or unset).
2. Restart `engramory-mcp` (`http://127.0.0.1:8005/health`) and `engramory-worker` via Stage cutover.
3. **Implementation note:** Early `PLAN-027` design notes referenced `ENGRAMORY_CACHE_ENABLED=false`; the shipped code keys strictly off `ENGRAMORY_CACHE_URL`.

## 2. Database Down-Migrations (`0014` & `0015`)

Schema rollbacks MUST execute inside bounded `lock_timeout = '5s'` transactions in strict reverse order (`0015` first, then `0014`) using a `SUPERUSER` or `BYPASSRLS` Postgres role (required when altering `FORCE ROW LEVEL SECURITY` tables). Run against direct Postgres `:5432` (bypassing PgBouncer `:6432`):

```bash
# Step 0: Stop or roll back engramory-mcp and engramory-worker to a pre-0014 build via Stage EaC
#         so live replicas do not contend on locks or query dropped sidecar tables (memory_usage_stats, distillation_leases)

# Step 1: Roll back Migration 0015 (drops retention indexes and restores default memories_supersedes_fkey)
psql "$ENGRAMORY_SUPERUSER_DSN" -v ON_ERROR_STOP=1 -f db/migrations/down/0015_retention_and_audit_hygiene.sql

# Step 2: Roll back Migration 0014 (drops distillation_leases, memory_usage_stats, and episode indexes)
psql "$ENGRAMORY_SUPERUSER_DSN" -v ON_ERROR_STOP=1 -f db/migrations/down/0014_episode_index_and_usage_stats.sql
```

Verify post-rollback table state and ensure running replicas are pinned to a compatible build before re-enabling traffic.

## 3. SSE Gateway, Distillation Routing, Retention & Health Probes

Key 24x7 runtime controls implemented in `src/engramory/mcp/server.py`, `src/engramory/workers/distillation.py`, and `src/engramory/workers/runner.py`:

| Parameter | Default | Role |
|---|---|---|
| `ENGRAMORY_MAX_SSE_SESSIONS` | `256` | Maximum active SSE client sessions before new streams are rejected |
| `ENGRAMORY_SSE_IDLE_TIMEOUT_SEC` | `1800` | Idle eviction timeout for event-driven SSE streams |
| `ENGRAMORY_SSE_KEEPALIVE_SEC` | `15.0` | Keepalive heartbeat cadence for active SSE connections |
| `ENGRAMORY_DISTILLER_MODEL` | unset (falls back to `ENGRAMORY_CHAT_MODEL`) | Infiro / LiteLLM route name used by reflection and `memory_distill` |
| `ENGRAMORY_DISTILL_COOLDOWN_SEC` | `60` | Minimum per-agent cooldown between `memory_distill` calls |
| `ENGRAMORY_RETENTION_ENABLED` | `true` | Enables periodic worker cleanup (`ENGRAMORY_RETENTION_INTERVAL_SEC=3600`, `ENGRAMORY_RETENTION_BATCH_LIMIT=1000`) |
| `ENGRAMORY_EPISODE_RETENTION_DAYS` | `90` | Retention horizon for reflected L1 `episodes` (`ENGRAMORY_RETRIEVAL_RETENTION_DAYS=90`, `ENGRAMORY_SUPERSEDED_RETENTION_DAYS=180`) |

### Readiness Check (`http://127.0.0.1:8005/health` and `/ready`)

Query `curl -fsS http://127.0.0.1:8005/health` (or container gateway `http://10.250.0.1:8005/health`) to inspect `postgres`, `neo4j`, `valkey`, and `nats` probes along with DB pool availability.

## 4. Troubleshooting `429` / `-32029` Rate Limits & Circuit Breakers

### Zero-Lua ZSET Rate Limiting (`429` / `-32029`)

MCP HTTP endpoints enforce zero-Lua `MULTI`/`EXEC` ZSET sliding-window rate limits in Valkey (with process-local deque fallback when `ENGRAMORY_CACHE_URL` is unset):

- **Controls:** `ENGRAMORY_RATE_LIMIT_ENABLED=true`, `ENGRAMORY_RATE_LIMIT_READ_RPM=600`, `ENGRAMORY_RATE_LIMIT_WRITE_RPM=120`, `ENGRAMORY_RATE_LIMIT_WINDOW_SEC=60`.
- **Symptom:** Excess calls return HTTP `429` with JSON-RPC error code `-32029`.
- **Triage:** Check noisy callers per tenant/subject, verify batch sizes for `memory_add` / `memory_search`, or temporarily raise `ENGRAMORY_RATE_LIMIT_READ_RPM` / `ENGRAMORY_RATE_LIMIT_WRITE_RPM` via Stage EaC.

### Adapter Circuit Breakers (`CircuitOpenError`)

Both `LiteLLMAdapter` (`ENGRAMORY_LLM_CB_THRESHOLD=5`, `ENGRAMORY_LLM_CB_RESET_SEC=30.0`) and `Neo4jGraphAdapter` (`ENGRAMORY_GRAPH_CB_THRESHOLD=5`, `ENGRAMORY_GRAPH_CB_RESET_SEC=30.0`) wrap upstream calls in `CircuitBreaker` (`closed` -> `open` -> single-probe `half_open`):

- **Neo4j open:** `AccessSurface` automatically falls back to PostgreSQL recursive CTE traversal (`ADR-03`); verify Bolt connectivity (`neo4j:7687`) and `/health`.
- **LiteLLM open:** Inspect Infiro proxy health (`litellm:4001/health`) and `ENGRAMORY_DISTILLER_MODEL` / `ENGRAMORY_EMBED_MODEL` route availability; probes resume automatically after `30.0s`.
