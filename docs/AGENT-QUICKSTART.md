---
id: doc-engramory-agent-quickstart
title: "Agent Quickstart — Remember and Retrieve Your First Memory"
kind: integration-guide
domain: aidoc-flow-engramory
namespace: ns:platform
status: active
autonomy_tier: green
watched_paths:
  - "src/engramory/cli.py"
  - "src/engramory/access/surface.py"
last_verified: 2026-12-16
---

# Agent Quickstart — remember and retrieve your first memory

Engramory is the aidoc-flow workspace's memory plane: agents store episodes,
the distillation pass turns them into retrievable memories, and retrieval
outcomes feed back into memory confidence.

**The agent interface is the `engramory` CLI** — the ADR-10 dev/CI face over
the authorized access surface. Any agent with a shell runs the same commands;
there is no per-vendor tool. Install first: [`INSTALL.md`](INSTALL.md).
Flag reference: `engramory <cmd> --help` and
[`sdd/06_SPEC/SPEC-07_cli_face.yaml`](sdd/06_SPEC/SPEC-07_cli_face.yaml)
(do not restate flags from memory — they drift).

Three tracks; all end with a retrieved memory and a recorded outcome.

## The loop (the model in five sentences)

`memory add` appends an **episode** (raw experience; idempotent by content
hash) and writes through to the L1 Valkey buffer for immediate recall via
`memory_recent_episodes`. `memory distill` (and self-scoped MCP `memory_distill`,
honoring `ENGRAMORY_DISTILLER_MODEL` and `ENGRAMORY_DISTILL_COOLDOWN_SEC=60`)
projects episodes into typed retrievable **memories**. `memory search`
(with optional `memory_types` filtering) returns scored hits, each carrying a
`retrieval_id`. `memory feedback` records whether a hit was `useful`,
`not_useful`, or `harmful` — this drives confidence updates, so **always close
the loop**. `memory_supersede` atomically replaces superseded facts while
preserving provenance lineage.

## Track A — AI agent in a terminal

```bash
# once per repo (see INSTALL.md for the DSN; optional --domain-id binds department focus)
export ENGRAMORY_DSN="${ENGRAMORY_DATABASE_URL:-postgresql://engramory:change_me@localhost:${POSTGRES_HOST_PORT:-5432}/engramory}"
engramory init --agent-id agent-support-01 --project-id my-project \
  --tenant-id default --domain-id billing --dsn "$ENGRAMORY_DSN"

# configure Virtual Employee archetype, specializations, and default brain_variant
engramory profile set --display-name "Billing Support Specialist #1" \
  --agent-type agent-support --role support --domain-id billing \
  --specialization stripe --specialization chargebacks \
  --brain-variant claude-sonnet-4-6 --distiller-model claude-sonnet-4-6

# remember a durable fact (tagged with optional specialization)
engramory memory add --content "this workspace pins postgres at pg18" \
  --kind note --specialization stripe

# make it retrievable (optionally under a second model variant), then find it
engramory memory distill
engramory --json memory search --query "postgres version" --specialization stripe

# close the loop with the retrieval_id from the hit
engramory memory feedback --retrieval-id <id> --outcome useful

# selectively promote a validated private skill to department or project scope
engramory memory promote --memory-id <id> --target-scope domain \
  --evidence-ref CHG-009-PROMOTE

# export a sanitized Brain Passport, offboard, or import into another tenant
engramory profile export-brain --out passport.json --redact-term acme
engramory profile import-brain --file passport.json --evidence-ref CHG-009-IMPORT

# retire a memory that turned out wrong (soft, audited)
engramory memory forget --memory-id <id> --reason "superseded by pg18 upgrade"
```

## Track B — CI / scripted usage

```yaml
- name: Record run outcome into engramory
  run: |
    pip install -e .
    engramory memory add --content "nightly eval: retrieval p95 held" --kind outcome
    engramory memory distill
```

Exit `3` is retryable (store unreachable) — `|| [ $? -eq 3 ]` keeps a
best-effort step green. Exit `1` is a real reject; do not route around it.

## Track C — interactive coding agent (Skill over the CLI)

Claude-based agents install the reference Skill; it carries the judgment
(what is worth remembering, when to search, always send feedback) and
delegates mechanics to the CLI:

```bash
mkdir -p .claude/skills/engramory-memory
cp <engramory-repo>/skills/engramory-memory/SKILL.md .claude/skills/engramory-memory/
```

**Other vendors** reach the identical capability by running the same CLI,
guided by their own instruction file pointing at this quickstart — see
[`AGENT-INTEGRATION.md`](AGENT-INTEGRATION.md) for per-vendor snippets.

## Curation discipline (what belongs in memory)

- **Store durable facts, not transcripts.** A decision, a lesson, a
  constraint, an outcome — not raw model I/O or logs.
- **Never store secrets, credentials, or personal data.**
- **Close the loop.** A search whose hits you used deserves a
  `memory feedback` call; it is the learning signal.
- **Forget deliberately.** `memory forget` is soft (end-dated, audited,
  provenance retained) — use it when a memory is wrong or superseded.

## Trust boundary (dev tier)

The identity in `.engramory/config.toml` is client-supplied and trusted only
under `ENGRAMORY_PROFILE=dev` (single-tenant dev host; the CLI refuses
otherwise, exit 2). Production access goes through the MCP gateway with
OIDC-verified identity (ADR-10). Every call — either face — is authorized
(default deny), audited, and fails closed.

## Deeper reading

| Question | Doc |
|---|---|
| Install / stand up the store | [`INSTALL.md`](INSTALL.md) |
| Virtual Employee hierarchy, `brain_variant` comparison & Brain Passports | [`VIRTUAL_EMPLOYEE_ARCHITECTURE.md`](VIRTUAL_EMPLOYEE_ARCHITECTURE.md) |
| Wire any agent vendor | [`AGENT-INTEGRATION.md`](AGENT-INTEGRATION.md) |
| Every flag + exit code | `engramory <cmd> --help` · [`sdd/06_SPEC/SPEC-07_cli_face.yaml`](sdd/06_SPEC/SPEC-07_cli_face.yaml) |
| The tool contract (memory, profile, knowledge, SDD & docs tools) | `sdd/06_SPEC/SPEC-01_access_surface.yaml` |
| Why CLI + Skill now, MCP gateway for production | `sdd/05_ADR/ADR-10_agent_facing_packaging.yaml` |
| Memory model (L0–L3, distillation) | [`MEMORY_DESIGN.md`](MEMORY_DESIGN.md) |
| 3-Tier Valkey Cache & 24x7 Architecture Decision | [`sdd/05_ADR/ADR-12_valkey_cache_and_24x7_hardening.yaml`](sdd/05_ADR/ADR-12_valkey_cache_and_24x7_hardening.yaml) |
| Valkey Cache, Rate Limits, Rollback & 24x7 Runbook | [`runbooks/valkey_cache_and_24x7_ops.md`](runbooks/valkey_cache_and_24x7_ops.md) |
