---
id: DOC-ENGRAMORY-VIRTUAL-EMPLOYEE-BRAIN
title: "Engramory Virtual Employee Hierarchy, Multi-Model Brain Variants & Portable Brain Passports"
kind: architecture
domain: memory-core
namespace: aidoc
status: active
autonomy_tier: green
watched_paths:
  - "src/engramory/access/surface.py"
  - "src/engramory/core/repository.py"
  - "src/engramory/workers/distillation.py"
  - "src/engramory/mcp/server.py"
  - "src/engramory/cli.py"
last_verified: "2026-12-03"
---

# Engramory Virtual Employee Hierarchy, Multi-Model Brain Variants & Portable Brain Passports

**Authority:** Engramory `ADR-05` (*Canonical Store*), `ADR-06` (*Governed Write & Fail-Closed*), `ADR-07` (*4-Level Scope Ladder*), `SPEC-01` (*AccessSurface*), `SPEC-02` (*Memory Store*), `SPEC-03` (*Retrieval & Graph*), `SPEC-07` (*CLI Face*), and `CHG-009` (`PLAN-024`, `v0.3.0`).

Engramory models every deployed agent instance as a **Virtual Employee** operating on a canonical PostgreSQL 18 spine (`127.0.0.1:5432`) and LiteLLM model gateway (`127.0.0.1:4000`). A tenant fleet (for example, `10` `agent-support` instances, `5` `agent-pm` instances, and `5` `agent-dev` instances) shares project and department knowledge at $O(1)$ memory cost while accumulating specialized, portable per-instance experience.

---

## 1. Three-Level Virtual Employee Fleet Taxonomy

### 1.1 Archetypes, Instances, and Specializations

Engramory separates **Agent Archetype**, **Virtual Employee Instance**, and **Instance Specialization** across L3 `agent_profiles`, L2 `memories.provenance`, and portable Brain Passports:

| Taxonomy Tier | Field | Example Values | Storage Location |
| :--- | :--- | :--- | :--- |
| **Agent Archetype (Class)** | `agent_type` | `"agent-support"`, `"agent-pm"`, `"agent-dev"` | `agent_profiles.standing_preferences->>'agent_type'`, `memories.provenance->>'agent_type'` |
| **Virtual Employee Instance** | `agent_id` | `"agent-support-01"` .. `"agent-support-10"` | Composite primary key `(tenant_id, agent_id)` on `agent_profiles`; private `scope='agent'` L1/L2 wall |
| **Specialization & Department** | `specializations` + `domain_id` | `["stripe", "chargebacks"]`, `domain_id="billing"` | `agent_profiles.standing_preferences->'specializations'`, `memories.provenance->'specializations'`, `memories.domain_id` |

### 1.2 Experience-Ranked Roster Discovery (`agent_roster_list`)

Layer-1 Stewards and routers discover and rank specialist instances within a tenant via `AccessSurface.agent_roster_list` (`engramory profile list`):

- Filters by `domain_id`, `agent_type`, `role`, and `specialization`, gated by `_enforce_domain_boundary` so non-`space` callers cannot query foreign departments.
- Left-joins live `scope='agent'` L2 memory aggregates (`active_skill_count`, `mean_confidence`, `brain_variants`) ordered by `mean_confidence DESC, active_skill_count DESC, agent_id ASC`.

### 1.3 Wave P0 Ownership, Feedback & MCP Hardening (`CHG-010`)

- **Metadata & Scope Pinning (`C1`):** `memory_add` strips reserved keys (`_verified_space_scope`, `scope`, `effectiveness_score`, `producer`, `origin`, `agent_type`, `calibration_delta`) before persistence; `reflect()` binds `target_scope` (`project` requires `project_id`, `domain` requires `domain_id`, `space` requires `_verified_space_scope`).
- **Ownership & Quorum (`C2`):** `memory_forget` and `memory_feedback` enforce caller ownership across `agent`/`project`/`domain` scopes and write denial audits; `record_feedback` reverses prior `applied_delta` cleanly on signal change and requires `>= 2` distinct harmful-voting agents to quarantine shared memories.
- **FastAPI MCP & Fail-Closed OIDC (`C7`):** `McpServer` serves persistent `/sse` + session-bound `/messages` + `/mcp` over FastAPI/Uvicorn, rejects `?token=` query params with `401`, blocks `stdio --auth` and unauthenticated non-loopback binds, requires `evidence_ref` on `sdd_ingest`, and enforces strict boolean `is_superuser` / non-defaulted `tenant_id`+`project_id` in `claims_to_actor_context`.

---

## 2. Four-Level Visibility Lattice (`ADR-07`)

### 2.1 Zero-Copy Shared Memory & Private Experience

Every Virtual Employee query executes a single scoped SQL read (`Repository.get_memories`) over the 4-level `ADR-07` visibility ladder without duplicating rows across instances:

```mermaid
flowchart TD
    T["Level 4: Tenant Space (tenant_id, scope='space')"] --> D["Level 3: Department / Domain Space (domain_id='billing', scope='domain')"]
    D --> P["Level 2: Shared Project Space (project_id='checkout', scope='project')"]
    P --> A1["Level 1: Virtual Employee Instance (agent_id='agent-support-01', scope='agent')"]
    P --> A2["Level 1: Virtual Employee Instance (agent_id='agent-support-02', scope='agent')"]
```

- **Private Instance Brain (`scope='agent'`):** Stores personal L1 episodes and distilled L2 procedural/episodic skills for a single `agent_id` (`agent-support-01`). Unrelated instances never load these rows into context or HNSW searches.
- **Shared Project Space (`scope='project'`):** Shared by all instances (`support`, `pm`, `dev`) assigned to `project_id`.
- **Department Space (`scope='domain'`):** Shared by all instances holding `domain_id` (for example, `"billing"`), with department spoofing blocked by `AccessSurface._enforce_domain_boundary`.
- **Tenant Space (`scope='space'`):** Organization-wide policies and conventions visible across the tenant.

### 2.2 Governed Skill Promotion (`memory_promote`)

When a Virtual Employee validates a high-value `scope='agent'` skill, `AccessSurface.memory_promote` (`engramory memory promote`) elevates the memory to `scope='project'`, `scope='domain'`, or `scope='space'`:

- Enforces `evidence_ref` (`ADR-06`), source visibility (`_SCOPE_CLAUSES`), and ladder monotonicity.
- Enforces Persona confinement (`ActorContext.agent_role` / `roles` / `persona_instance_id`): isolated Persona copies are confined to `scope='agent'` writes and denied direct `memory_promote`, while cross-agent promotion requires an independent Judge/Steward (`approver_type`, `judge_verdict_sha256`, optional `judge_attestation`) with distinct `judge_model != generator_model` family SoD.
- Deduplicates across retries and sibling instances via `Repository.find_existing_promoted_memory` without `MAX_K` truncation.

---

## 3. Multi-Model `brain_metadata` & A/B Benchmarking

### 3.1 Parallel `brain_variant` Distillation

Engramory tracks structured `brain_metadata` (`brain_variant`, `distiller_model`, `extraction_model`, `embedding_model`, `rag_params`) across L3 `brain_config`, L2 `memories.provenance`, and L0 `kb_sections.media_metadata`:

- `Repository.get_unreflected_episodes` and `get_active_agents_with_unreflected_episodes` scope their `NOT EXISTS` check by `(m.agent_id, coalesce(m.provenance->>'brain_variant', 'default'))`.
- Operators can run `reflect()` (`engramory memory distill --brain-variant ... --distiller-model ...`) multiple times over the exact same L1 episodes to maintain 2+ parallel distilled knowledge copies per agent instance.

### 3.2 Side-by-Side Comparison (`agent_brain_compare`)

`AccessSurface.agent_brain_compare` (`engramory profile compare-brains --variant-a ... --variant-b ...`) benchmarks two brain variants across:

- `skill_count`, `mean_confidence`, and `mean_token_count`.
- Closed-loop retrieval feedback (`total_retrievals`, `useful_count`, `not_useful_count`, `harmful_count`, `useful_rate`) aggregated across both active and quarantined memories of the variant.
- Live side-by-side query hit lists, overlap ratio, and recommended winning variant (`winner`).
- Non-mutating read-only benchmarking (`CHG-013`): `agent_brain_compare` queries `get_memories()` without recording `memory_retrievals` or mutating `retrieval_count`, backed by lazy per-loop `AsyncConnectionPool` and migration `0013` partial indexes (`idx_memories_tenant_domain_live`, `idx_memories_tenant_variant_live`).

---

## 4. Sanitized Portable Brain Passports & Tenant Offboarding

### 4.1 Export, SHA-256 Integrity, & Archetype Guard

To reassign or clone a specialized Virtual Employee across tenants without leaking customer PII or raw L1 logs:

1. **Sanitized Export (`agent_brain_export`):** Enforces `_enforce_domain_boundary` and `min_confidence` filtering in SQL (`Repository.get_memories`), exporting only L3 `standing_preferences` and high-confidence L2 `scope='agent'` skills. `sanitize_portable_value` recursively scrubs secrets, `bolt`/`neo4j` + SQL DSNs, emails, URLs, IPv4/IPv6 (preserving ISO-8601 timestamps), UUIDs, `Mapping` subclasses, and length-sorted word-bounded `redact_terms`, sealing the bundle (`engramory.brain_passport.v1`) with `passport_sha256` while keeping `brain_metadata` model identifiers intact.
2. **Transactional Offboarding (`agent_space_offboard`):** Retires live `scope='agent'` memories, deletes private `scope='agent'` episodes (handling NULL/empty scope safely via `NULLIF`), and removes the L3 profile on the source tenant while preserving shared `project`/`domain`/`space` artifacts.
3. **Governed Import & Wave P1 Hardening (`agent_brain_import`, `CHG-011`):** MCP `agent_brain_import` removes integrity override parameters from its tool schema and forces `verify_integrity=True` and `allow_type_override=False`. Imports enforce `_enforce_domain_boundary`, validate `evidence_ref` and `passport_sha256`, screen all fields via NFKC-normalized `inspect_memory_write()`, enforce tz-aware ISO-8601 and finite floats on `ExperienceEvent`, and execute LLM synthesis + `consolidate()` while scoping `memory_learning_health(..., scope='agent')` strictly to `ctx.agent_id`.
