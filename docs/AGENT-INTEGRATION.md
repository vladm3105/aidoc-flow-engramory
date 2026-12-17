---
id: doc-engramory-agent-integration
title: "Using Engramory from an AI Agent"
kind: integration-guide
domain: aidoc-flow-engramory
namespace: ns:platform
status: active
autonomy_tier: green
watched_paths:
  - "src/engramory/cli.py"
  - "src/engramory/mcp/server.py"
last_verified: 2026-12-16
---

# Using Engramory from an AI agent — any vendor

> How an AI coding agent of any vendor uses Engramory as its memory, through
> the `engramory` CLI (ADR-10 dev/CI face; contract:
> `sdd/06_SPEC/SPEC-07_cli_face.yaml`). Companion: worked first-memory walk
> in [`AGENT-QUICKSTART.md`](AGENT-QUICKSTART.md); the Claude reference Skill
> at `../skills/engramory-memory/SKILL.md`.

## The one idea

**Engramory's agent interface is exposed over two thin faces on `AccessSurface` (ADR-10): the `engramory` CLI and the MCP gateway.**
Every agent, regardless of vendor, remembers and retrieves through the same
command groups (`init · memory · knowledge · sdd · docs · profile · status`) or
the corresponding MCP tools (`memory_*`, `knowledge_search`, `sdd_*`, `docs_*`).
Agents differ only in *how they are told* to invoke Engramory — the instruction
surface each vendor reads (`SKILL.md`, `GEMINI.md`, `AGENTS.md`,
`.github/copilot-instructions.md`, a rules file) or its MCP server configuration.
The instruction file carries the **judgment** (what is worth remembering, when
to search, always close the feedback loop); the CLI and MCP gateway carry the
**mechanics**.

The MCP gateway (`engramory mcp` for stdio or `engramory mcp --transport sse` for
authenticated HTTP) is the production face (ADR-10), while the CLI covers every
shell-capable dev/CI agent.

## The integration pattern

An agent is taught to use Engramory by putting three things into its native
instruction file, and nothing more:

1. **Triggers** — "at session start, `memory search` what you know about this
   project; when you learn a durable fact (a decision, constraint, lesson,
   outcome), `memory add` it; after using a retrieved hit, send
   `memory feedback`."
2. **The curation discipline** — durable facts, not transcripts; never
   secrets, credentials, or personal data; forget deliberately (soft,
   audited).
3. **A pointer to the mechanics** — "run `engramory <cmd> --help`; see
   `docs/AGENT-QUICKSTART.md`."

Do **not** restate the CLI's flag reference inside the instruction file — it
drifts. Point at SPEC-07 / `--help` instead.

## Per-vendor setup

| Agent / host | Instruction surface | How to wire it |
|---|---|---|
| **Claude** (Claude Code, claude.ai) | `.claude/skills/engramory-memory/SKILL.md` | Copy the reference Skill (below) |
| **Gemini** (Gemini CLI) | `GEMINI.md` at repo root | Add the memory snippet (below) |
| **OpenAI Codex** | `AGENTS.md` at repo root | Add the memory snippet |
| **GitHub Copilot** | `.github/copilot-instructions.md` | Add the memory snippet |
| **Cursor / Windsurf** | `.cursor/rules/*` / `.windsurfrules` | Add the memory snippet |
| **Any other shell agent** | that agent's rules file | Add the memory snippet, pointing at `AGENT-QUICKSTART.md` |

### Claude — the reference Skill

```bash
mkdir -p .claude/skills/engramory-memory
cp <engramory-repo>/skills/engramory-memory/SKILL.md .claude/skills/engramory-memory/
```

The Skill is the worked reference for what every other vendor's instruction
file should say.

### Every other vendor — the memory snippet

Paste into the vendor's instruction file:

```markdown
## Engramory — persistent memory for this repo

This repo uses Engramory as agent memory (CLI: `engramory`; requires a one-time
`engramory init` — see `docs/INSTALL.md`).

- **Session start / read-after-write:** `engramory --json memory search --query "<current task topic>"` (optionally filtered by `memory_types: ["semantic", "procedural"]` on MCP `memory_search`); use `memory_recent_episodes` when immediate L1 working-memory recall is needed before distillation.
- **When you learn a durable fact** (decision, constraint, lesson, outcome — not transcripts, never secrets/credentials/personal data):
  `engramory memory add --content "<the fact>" --kind <decision|error|outcome|note>`, then trigger reflection via `engramory memory distill` or MCP `memory_distill` (subject to `ENGRAMORY_DISTILL_COOLDOWN_SEC=60` and configured `ENGRAMORY_DISTILLER_MODEL`).
- **After using a retrieved hit:** close the loop —
  `engramory memory feedback --retrieval-id <id> --outcome <useful|not_useful|harmful>`.
- **When a memory is wrong/superseded:**
  use MCP `memory_supersede` for atomic replacement, or retire directly via `engramory memory forget --memory-id <id> --reason "<why>"`.

Global flags: `--json` and `--config` must precede the command (e.g. `engramory --json memory search ...`).
Exit codes: 0 ok · 1 rejected (authz deny / invalid input; boundary working, do not route around) ·
2 config/usage (run `engramory init`) · 3 retryable (store down; try later).
Mechanics: `engramory <cmd> --help` / `docs/AGENT-QUICKSTART.md`.
```

## Multi-Agent Scoping & Trust Boundary

### Project Executor & Virtual Employee Isolation

Project executors and specialized Virtual Employee instances initialize with their repository ID, optional department focus (`--domain-id`), and isolated scopes:

```bash
export ENGRAMORY_DSN="${ENGRAMORY_DATABASE_URL:-postgresql://engramory:change_me@localhost:${POSTGRES_HOST_PORT:-5432}/engramory}"
engramory init \
  --agent-id agent-support-01 \
  --project-id my-project \
  --tenant-id default \
  --domain-id billing \
  --scopes "agent,project,domain" \
  --dsn "$ENGRAMORY_DSN"
```

`AccessSurface` enforces strict default-deny isolation: an agent configured for `my-project` and `domain_id="billing"` cannot search or alter memories belonging to other repositories or override `domain_id` to another department unless granted `space` scope. See [VIRTUAL_EMPLOYEE_ARCHITECTURE.md](VIRTUAL_EMPLOYEE_ARCHITECTURE.md) for multi-instance specialization (`agent_profile_upsert`, `agent_roster_list`), selective promotion (`memory_promote`), and cross-tenant Brain Passports (`agent_brain_export` / `agent_brain_import`).

### Operations Assistant (Supervisor) Scope

The Operations Assistant (Virtual CTO / fleet orchestrator) runs with broader scope grants (`domain` or `space`), allowing it to inspect specifications, cross-project architectural lessons, and the real-time `audit_records` stream.

### Trust Boundary

The CLI trusts `.engramory/config.toml` identity **only** in the dev tier (`ENGRAMORY_PROFILE=dev`; anything else exits 2 per ADR-10). Every call is authorized default-deny, audited, and fails closed — a denial (exit 1) is the authorization boundary working, not an error to work around.

### Security Gate Revocation Polling

When `SECURITY_GATE_URL` is configured, MCP token verification polls `GET /v1/gate/revocations` and fails closed on unreachable or invalid responses.

- **Service credential (`SECURITY_GATE_TOKEN` / `bearer_token`):** An explicit `bearer_token` argument takes precedence over the `SECURITY_GATE_TOKEN` environment variable (any leading `Bearer` prefix is stripped case-insensitively). Blank or unset values omit the `Authorization` header (client OIDC JWTs are never forwarded).
- **Transport security:** Whenever an `Authorization: Bearer` header is attached, the target MUST use `https://` over TCP or a Unix-domain socket (`unix://` or `http+unix://`, such as `unix:///run/platform-security/gate.sock`). Credential-bearing requests over plaintext `http://` TCP are rejected before cache lookup or network I/O.
