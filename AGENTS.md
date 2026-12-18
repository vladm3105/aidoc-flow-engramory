# AGENTS.md — working agreement for AI coding agents on Engramory

This file orients any AI agent (Claude Code, Codex, Hermes, custom) working on this repo.

## What Engramory is

The shared memory + knowledge core for our AI projects (aidoc-flow, iplanic, aidoc-flow-operations, ...).
It provides L0 knowledge base + L1 short-term + L2 long-term distilled + L3 per-agent memory, exposed through thin faces over one access surface (ADR-10): the `engramory` CLI (dev/CI face) and the MCP gateway (authenticated production face).

## Architecture you must respect

- **Ports & adapters.** Import from `engramory.ports`. Never call a vendor SDK or a concrete adapter from core/business code.
- **Postgres is canonical.** Distilled memory = plain rows (`content_raw` + `provenance` + embedding). The graph (Neo4j) and embeddings are **rebuildable projections**, not sources of truth.
- **One model gateway.** All LLM/embedding calls go through the LiteLLM endpoint (`LITELLM_BASE_URL`). Dev = Ollama; cloud = Vertex/Azure by config.
- **Migratable memory.** Always persist the raw text + embedding model + dims so memory can be re-embedded after a model/platform change.

## Conventions

- Language: Python 3.12. Lint/format: ruff. Tests: pytest.
- Config over code: projects/domains are YAML under `config/domains/`.
- Secrets only via `SecretsPort` / `.env` — never hardcode.

## Where things live

- `src/engramory/ports/` — interfaces the core depends on.
- `src/engramory/adapters/` — per-environment implementations (dev/gcp/azure).
- `src/engramory/access/` — `AccessSurface`, default-deny authorization (`authz.py`), OIDC JWT validation (`jwt_auth.py`), and `poisoning_guard.py` compatibility shim.
- `src/engramory/core/` — knowledge + memory logic, canonical `Repository`, poisoning guard (`poisoning_guard.py`), SDD context tools, and doc tools.
- `src/engramory/mcp/` — MCP gateway exposing tools to agents.
- `src/engramory/workers/` — reflection + consolidation (the distillation loop).
- `src/engramory/cli.py` — thin `engramory` CLI transport over `AccessSurface`.
- `db/migrations/` — SQL schema.
- `config/` — per-project / per-domain YAML config on the shared core.
- `docs/sdd/` — SDD lifecycle artifacts (BRD→IPLAN→CHG); `docs/sdd/05_ADR/` = canonical implementing ADRs.
- `plans/` — verified implementation plans (`PLAN-001`..`PLAN-026`).
- `docs/` — architecture, memory design, conceptual ADRs (`docs/adr/`), research.

## Before you finish

Run `task check` and `task ci`. Record non-trivial design choices as an ADR: canonical
implementing decisions go in `docs/sdd/05_ADR/`; conceptual/descriptive records live
in `docs/adr/`.

<!-- agents-canon:begin -->
<!-- managed by aiops-harness (aidoc-flow-agents-config) — edits inside this block are overwritten on deploy -->
## Agent working agreement (aiops-harness / aidoc-flow-agents-config)

This repository follows canonical AI agent rules, skills, and governance deployed from **aiops-harness** (`$AIOPS_HARNESS_ROOT/.agents`, consolidating `aidoc-flow-agents-config`). `AGENTS.md` is the single authoritative agent instruction file (`CLAUDE.md` is deprecated and forbidden).

### Operating rules

- **Instruction discovery:** Read the applicable `AGENTS.md` and `.agents/rules/` before editing. More specific rules take precedence. Reusable workflows live in `.agents/skills/`.
- **Worktree state:** Inspect worktree state before editing (`git status`). Never silently stage or overwrite unrelated changes.
- **Gitea-Primary Promotion & Git Governance Mandate — Agent-Only Shipping & Paperclip Approval Gate (`dev -> staging -> main` on Gitea + One-Way GitHub Backup):** Across all repositories in the ecosystem, the **default upstream tracking branch MUST be `gitea/dev`** for all active development, local CI, and machine-speed integration (`BASE_BRANCH=dev`). Always fetch fresh `gitea/dev` before creating a feature branch or worktree (`git fetch gitea dev` / `task worktree`), and run merge-only `task sync` whenever behind `gitea/dev` before `task review` and `task autoship` (`REQUIRE_FRESH_BASE=1`; never rebase pushed commits or force-push). **All tasks MUST be shipped by agents via `task review` + `task autoship`** (never ask a human operator to manually run `task ship`), merging automatically on green via server-side `.gitea/workflows/auto-merge.yml` (shared ephemeral `runsc` runners). **Task approval is governed exclusively by Paperclip status (`platform-paperclip` Approval Gates):** planned tasks start in **`green` or `yellow` ONLY** (never upfront `red`); when policy warnings or elevated gates trigger on planned work, `yellow`-tier warnings invoke Paperclip's independent **LLM-Judge** or Virtual CTO (`cto`/`cto_popm` when `plan_approved=True` under an approved `plan_sha256` + `plan_scope_repos` envelope via `aiops-harness paperclip request-approval` / `judge-evaluate`), whereas runtime `red`-tier escalations, `ALLOW_TEST_DELETION=1`, unapproved `plan_sha256`/scope drift, or judge escalations require human approval in Paperclip UI (`--force-human`, `BlockedOnApproval`) or operator CLI break-glass (`aiops-harness paperclip approve`, see `docs/PAPERCLIP_BREAKGLASS_APPROVAL_CLI_RUNBOOK.md`), then ship via `task autoship`. **Plan approvals (`PLAN-015`):** upstream `plans/PLAN-*.md` envelopes accept Paperclip Web UI (`POST /ui/api/issues/{id}/approve-plan`), TTY-gated human CLI break-glass (`aiops-harness paperclip approve-plan`), or autonomous 2-of-2 Virtual Staff LLM-Operator quorum (`aiops-harness paperclip request-plan-approval [--wait-veto]`, with cancelable timed `plan_approval_gate` HOTL veto windows manageable via UI or TTY-gated `aiops-harness paperclip veto-window approve-now|veto`). Both **staging (`staging`) and production (`main`) promote directly on Gitea** one hop at a time (`dev -> staging -> main`, `PROMOTION_AUTONOMOUS="staging main"`) via `task autopromote -- <branch>`, merging automatically with `--merge` (never `--squash`, never deleting `dev`/`staging`) via `.gitea/workflows/auto-merge.yml` once required checks pass (`verify`, `verify-source` with Ed25519 attestation), then syncing one-way to GitHub (`github/{dev,staging,main}`, `v*` tags, `refs/notes/gitea-verify`) as an offsite backup via `task mirror` (never force-pushed; explicit `PROMOTION_FORGE=github` opts into Split-Forge). Never commit directly to `dev`, `staging`, or `main`; never invoke raw `gh pr merge`; clean up task worktrees (`git worktree remove` before `git branch -D`) and prune remotes after merge.
- **Minimal edits:** Make the smallest defensible change. Read source before changing it. Verify assumptions against authoritative files.
- **Documentation-First & SDD-First (`Seed -> Module -> SDD -> Code`):** Start new projects and subsystems with Tier-1 Seed docs (`docs/seed/00_index.md`, `architecture/`, `adr/`, `agent-surface/`) before writing code. Follow the canonical 4-stage flow for every post-seed change: **Stage 0** Classify (`sdd-chg-flow`: `HOTFIX`/`CODE2S`/`CODE2C`/`SEED2C`/`DIR2C` [strictly `C1`]/`SDD2C`, or `GATE-SPEC` for `.aidoc/framework/`); **Stage 1** Upstream Design (`plans/PLAN-NNN_<slug>.md` via `verified-planning` + `check_plan.py`; optional for trivial `C1` tracked via Paperclip task `pc-task-*` + `C1 CHG` + scoped `IPLAN`; never replaces `CHG`+`IPLAN` in SDD repos); **Stage 2** Authorize via `docs/sdd/09_CHG/CHG-NN_*.yaml` (`chg_lint.py`, zero code steps; run Phase 0 SDD cascade for `SEED2C`/`SDD2C`); **Stage 3** Execute via `In Progress` `docs/sdd/08_IPLAN/IPLAN-NN_*.swf.yaml` + `docs/sdd/graph/SLICE-NN_*.graph.yaml` (`iplan verify` 3-way YAML parity across `CHG`/`IPLAN`/`SLICE`); **Stage 4** Code, update `docs/` atomically (`docs-lint` and `docs-drift` must pass), and close out. When an operator requests documentation generation (e.g. "Create a full set of documentation for the project as discussed"), follow the 4-step on-demand protocol: (1) **Context & Scope Intake:** Determine whether the request targets Plane-A SDD specifications (`01_BRD` through `09_CHG`), Plane-B operator/developer runbooks (`docs/*.md`), or both; (2) **Tool Selection:** Invoke `docs_scaffold` / `aiops-harness docs scaffold` for Plane-B scaffolding, `sdd_scaffold` for Plane-A SDD layers, `docs_validate` / `aiops-harness docs lint --strict` for AST and chunk linting, `docs_check_drift` for git drift audits, `docs_export_llms` for LLM representation, and `docs_build_portal` for Starlight+Scalar portal staging; (3) **Frontmatter & Chunk Invariant:** Enforce mandatory 9-key frontmatter (`DOC-FM-000`), <=450 words per H2/H3 section, no deictics, and explicit host:port addresses (`127.0.0.1:<port>` or `10.250.0.1:<port>`); (4) **Autonomous Execution & Verification:** Run `task check` and strict doc linting (`uv run aiops-harness docs lint --strict --json`) before reporting completion.
- **Verification:** Run the narrowest relevant check after every edit, then full gate (`task check` / `task ci`) before reporting completion. Never claim success without read-back or state verification.
- **Durable records:** Keep factual claims, test evidence, and architecture decisions in machine-verifiable files (plans, ADRs, test results).
- **Recommendations on open questions:** Whenever the agent has open questions or generates recommendations on open questions: (1) provide **3 distinct recommendations** per question with clear rationale and trade-offs; (2) critically review the generated recommendations and **score each from `1` to `5`** based on **best practices** (platform standards, security, SDD/EaC compliance, maintainability) and **practical use** (operational simplicity, execution feasibility, blast radius), where a higher score is better (`5` = best), highlighting the top-scored recommendation; (3) **use the recommendation with the highest score and continue without asking an operator**.
- **Plan convergence & CHG chains (`plan-gate: v2`):** Opt into `.agents/skills/verified-planning/check_plan.py --v2` (`<!-- plan-gate: v2 -->`) for hash-pinned 4-pillar `## Task convergence` locking (`LOCKED`/`FIX`/`STALE`/`PROBE`/`REDESIGN`), `<= 3`-pass split gating, and `CHG`-governed Pass-2 auto-chains (`CHG-L021`, `SWF-L010`, `iplan evaluate-split`).
- **Subagent delegation:** Delegate independent, bounded, read-heavy analysis to custom agents (`.agents/agents/`). Read back at least 3 specific changes after any write.
- **Three-Layer One-Way Plane Boundary (`L1 Stewards/Operator -> L2 Agents/IDE -> L3 Agent's Harness`):** Enforce strict downward-only dependencies across the three architectural planes: **Layer 1 (`aiops-synchora` / Human Operator, formerly `aiops-saas-stewards`)** owns fleet supervision, tenant lifecycle, declarative NATS JetStream pipeline subscriptions (`CANONICAL_STEWARD_PIPELINES`), and warranted workflow dispatch; **Layer 2 (`aiops-agent-support`, `aiops-agent-pm`, `aiops-agent-dev`, IDE/CLI Agents, `aiops-edge-runner`)** owns cognitive reasoning and domain execution (requiring a Layer-1 Steward `X-Agent-Warrant` in `stage`/`prod` via `SecurityGatePlugin.pre_task_execute`, with direct CLI/IDE `warrant-local` calls restricted to `dev`/`test`), consuming Layer 3 via MCP/skills (Mode A) or `HarnessKernel.from_consumer()` SDK + `consumer_hook` callbacks (Mode B); **Layer 3 (`aiops-harness`)** is the deterministic Execution, Tooling, SDK & 8-Canon Governance Harness ("The Agent's Harness", providing 10 built-in capability plugins) with zero upward imports of Layer 1 or Layer 2 packages.
- **Platform security & orchestration planes:** Deliver runtime secrets exclusively via OpenBao `/dev/shm` (`0600`) sinks (never plaintext `.env` on disk); enforce `platform-security` (`platform_security.authz` & `platform_security.identity` / Security Gate `:8095`/`:18095`/UDS with Ed25519 `X-Agent-Warrant` and namespace repo isolation), `platform-paperclip` v0.5.0 (sole engineering issue and task tracker `pc-task-*` — no issues or tasks on GitHub/Gitea, lease-epoch fencing `X-Paperclip-Lease-Epoch`, `SpendTripwire`), and NATS JetStream (`EVENTS_PAPERCLIP`, `INBOX_AIOPS_PM`) + Temporal (`ExecutePaperclipTaskWorkflow`) across agent workflows.
- **Paperclip-First Task Creation & Execution Gate:** `platform-paperclip` (`--env stage`, `https://paperclip.int.aiops-flow.io`) is the **Paperclip Engineering Control Plane** (centralized internal tasks and agents activity manager/tracker). No execution tasks without Paperclip tasks: before starting any non-trivial implementation, bugfix, remediation, or multi-step operational task (anything beyond a read-only question or review), first search existing tasks (`paperclip list --env stage`), submit any newly identified work via `aiops_paperclip_submit` / `aiops-harness paperclip submit --env stage` (following `submit-feedback`), read it back (`paperclip get`), and take custody (`paperclip checkout` or `InProgress` notice) **before** allocating worktrees or editing code. Keep proper and actual status during and after execution (`CheckedOut`/`InProgress` -> `InGiteaCI` -> `Resolved`/`AutoMerged` or `Blocked`/`Cancelled`) via `Closes: pc-task-*`, `paperclip post-notice`, `paperclip update`, `paperclip get` read-back, and Engramory distillation.
- **External actions:** Use approval gates before deleting, overwriting, force-pushing, or publishing outside the workspace. Never self-approve.
- **Stage-Only Deployment (`aiops-harness` + `platform-stage-ops` Only), Canon CI/CD & Multi-Task Cutover (`PLAN-062`):** All Stage (`100.88.0.2`) and `corridor` deployments MUST flow exclusively through `aiops-harness` (`task review` + `task autoship`) into `platform-stage-ops` (`.gitea/workflows/deploy-stage.yml`). Never run manual/direct SSH edits, `scp`, `docker compose`/`docker run` mutations, or direct local `tofu apply` / `stage_ops.py apply` against Stage (read-only verification only). All CI/CD pipelines are governed exclusively in `aiops-harness` — never create separate/bespoke CI or deploy pipelines in spoke repos. For multi-task waves: coalesce `green`/`yellow` stateless tasks into 1 Release-Train Cutover PR (`<= 3` services, `<= 5` folded tasks) from cumulative `gitea/dev` HEAD OCI images, **isolate** `yellow` `cto`/`cto_popm`-oversight, stateful DB/migration (`STATEFUL_PREFIXES`), or runtime `red`-escalated tasks, serialize `platform-stage-ops/dev` merges, place 1 umbrella `yellow` `pc-task-*` first with `Folded-Tasks:` below, and complete per-task live verification + `INV-PC-09` approval before `Resolved`.
- **Virtual Projects & 3-Layer Identity Model (`PLAN-061`, `CHG-43`):** Logical Virtual Projects (`aiops` for all non-`b-local` ecosystem repos, `b-local` for `b-local`/`b-local-privy`) are governed by the single-SSOT `registry/projects.yaml` (bundled in Layer-3 `aiops_harness.identity`). Entities and work items carry 3-layer identity (`entity_uid` UUIDv7 + SHA-256 `<2char>-<8..32hex>` `short_id` + optional virtual-project `AIOPS-*`/`BLOCAL-*` `human_alias`), multi-subproject scope (`project_slug`, `sub_project`, `affected_sub_projects`), and server-verified execution attribution (`execution_agent_uid`, `execution_model`, `verified_route_id`). Paperclip API/CLI lookups accept all 5 task reference forms (`pc-task-*`, `tk-<hex>`, `AIOPS-*`/`BLOCAL-*`, UUIDv7, unambiguous `>=6-hex` prefix) and canonicalize them pre-auth, while commit/PR regex parsers in CI and `deploy_gate` require the 4 explicit prefixed/UUID forms (`pc-task-*`, `tk-<hex>`, `AIOPS-*`/`BLOCAL-*`, UUIDv7). Mint new plan/SDD 3-layer IDs via `aiops-harness identity mint` (`plans/PLAN-pl-<8hex>_<slug>.md`, `chg start --id auto`, `iplan compile --id auto`); `PaperclipClient.submit_task()`/`checkout_task()` auto-populate `execution_model` from `PAPERCLIP_EXECUTION_MODEL` -> `AIOPS_EXECUTION_MODEL` -> `PAPERCLIP_GENERATOR_MODEL` when `--execution-model` is omitted.
<!-- agents-canon:end -->

<!-- aidoc-local-flow-ci:begin -->
<!-- managed by aidoc-local-flow-ci 1.1.0 — edits inside this block are overwritten by .ci/bin/update -->
## CI protocol (aiops-harness / aidoc-hybrid-ci)

This repository uses the **aiops-harness** hybrid CI framework (`$AIOPS_HARNESS_ROOT/.ci`, consolidating `aidoc-hybrid-ci`). Commands, output format and
rules are identical in every repository and every language. Follow this protocol exactly.

### Commands

| Command | When |
|---|---|
| `task doctor` | First thing in a new repo or worktree. Fix every `FAIL` before coding. |
| `task --list` | Discover tasks. Service tasks are named `<service>:<task>`. |
| `task fmt` | Auto-fix formatting (code, whitespace, final newlines, Markdown). Run freely. |
| `task check` | Fast gate (format, lint, types, Markdown/YAML/shell/workflow lint). After every meaningful edit. |
| `task <service>:test -- <filter>` | Targeted tests while iterating. |
| `task ci` | Full gate. Must end with `RESULT: pass` before you report work as done. |
| `task review -- --issue <N>` | Self-review: Pass 1 (`task ci`) + Pass 2 (independent reviewer) on your committed change. |
| `task ship` | Human-approved. Request it only after `task ci` (and `task review`, if required) pass. |
| `task autoship` | Only where `.ci-config` lists the base branch in `SHIP_AUTONOMOUS_BRANCHES`: ship + auto-merge. |
| `task sync` | Update your branch with the base branch; resolves conflicts per the conflict protocol below. |
| `task -x pr-status -- --watch` | Poll the forge's view of your PR until it merges (github: re-arms `--auto` if protected; gitea: merges on green). Exit 10 = conflicts → `task sync`; exit 12 = `conflict:human` → stop. |
| `task cleanup -- <branch>` | After the PR is merged: remove worktree and branches (run from the main checkout). |
| `task autopromote -- <branch>` | Autonomous promotion PR (`staging`/`main`, `PROMOTION_AUTONOMOUS="staging main"`); server `.github/workflows/auto-merge.yml` merges on green. |

### Reading results

- `.ci-out/summary.json` — machine-readable result of the last `check`/`ci` run:
  `status`, `failed[]`, `warnings[]`, and `checks[]` with `status` (`pass`/`fail`/`timeout`/`warn`/`cached`/`skipped`) and `log`.
  `warn` = a report-only check failed: it does not block, but mention it in your report.
- `.ci-out/logs/<service>__<task>.log` — full output of one check.
- Read these files instead of re-running commands to see output. `cached` means inputs are unchanged since the last pass.
- Exit codes named in this protocol are raw codes: read them with `task -x <task>` (`--exit-code`); plain `task` reports 201 for any failure.

### Work loop

1. Edit → `task check` → fix.
2. Run targeted tests for the area you changed. Add or update tests for every behaviour change.
3. `task ci` → on failure: read `summary.json`, open the failing log, fix the **root cause**, re-run.
4. If the same check still fails after **3 genuine fix attempts**: stop. Report the failing check,
   the relevant log excerpt, your hypotheses and what you tried. Do not keep guessing.
5. Author audit & self-review: run `author-self-review` skill + `task check` before committing.
   When `.ci-config` has `REVIEW=required`: commit, then `task review -- --issue <N>` (or
   `--requirements <file>`). Pass 0 runs static heuristics before Pass 1/2. Reviewer is independent:
   never paste reasoning into requirements. `REVISE` → fix & review; `BLOCK` → stop & report.
   Otherwise, if `AUDIT_TRAIL=required`: pushed commits need `Multi-agent self-review per OPS-0065
   (<agents>): <verdict summary>`. Never write founder-override (`Self-review skipped per founder OK`)
   unless the human explicitly authorized it in this session. Read status: `task review -- --status`.
6. Done = `task ci` passes (and `task review` is PASS when required). Report "ready to ship" with
   changes, tests, and any `warnings`. Run `task autoship` (or operator-authorized `task ship`), then
   `task mirror` and `task autopromote -- <branch>` (`staging`/`main`), and `task cleanup -- <branch>`.

### Merge conflicts ("This branch has conflicts that must be resolved")

You resolve conflicts on your own feature branch without a human, within the limits of
the conflict protocol (canon `docs/CONFLICT_RESOLUTION.md`:
`https://github.com/vladm3105/aidoc-hybrid-ci/blob/main/docs/CONFLICT_RESOLUTION.md` —
this repo vendors only `.ci/`, not the canon docs). Merge-only: never rebase pushed
commits, never force-push.

1. Before `ship`/`autoship`, and whenever `task -x pr-status` exits 10: `task -x sync -- --check`, then `task -x sync`.
2. Exit 0 → merged (class A clean / class B lockfile or changelog handled automatically). Continue at step 5.
3. Exit 20 → class C files await you. `task sync -- --brief` shows what the base side changed and why.
   Edit each file so **both** intents survive, remove every marker, `git add` it, then
   `task sync -- --continue`. Never take a side wholesale (`checkout/restore --ours/--theirs`,
   `merge -X ours/theirs`, `-s ours`). If one side is genuinely superseded, keep the other and pass
   the reason: `task sync -- --continue -m "<why>"`.
4. Exit 30 → escalated (CI/governance config, migrations, delete/rename/binary/submodule, too
   many files or attempts). The merge was aborted; the PR is labelled `conflict:human`. Stop and report.
5. `task ci`, then `task review -- --issue <N>` again (the diff changed; the reviewer sees the
   conflict record), then `task ship`/`task autoship`. Ship refuses while the branch conflicts.

### Hard rules

- Always follow platform standards based on the approved technology stack (`technology-stack` canon; local checkout at `$TECHNOLOGY_STACK_ROOT`).
  Do not offer or use insecure, deprecated, or unapproved options (such as open public ports without
  NetBird mesh / Cloudflare tunnels, unauthenticated Docker socket mounts without `docker-socket-proxy`,
  un-sandboxed untrusted execution outside gVisor `runsc`, or in-memory mock databases instead of real PostgreSQL).
  All templates and tooling must be verified against that technology stack checkout. If a required tool or
  library is missing from the technology stack, you MUST explicitly halt, inform the operator, and request
  instructions on what tool or software to use before proceeding.
- Never bypass hooks or checks: no `--no-verify`, `git commit -n`, `LEFTHOOK=0`, `SKIP=`,
  `core.hooksPath` changes, `ALLOW_TEST_DELETION`, or changing `CI_BASE_BRANCH` / `GITLEAKS_LOG_OPTS`.
- Never edit `.ci/` (vendored framework, integrity-checked by `task doctor`).
- Never weaken checks: do not edit `Taskfile.yml`, `.ci-config`, `.ci-local/`, `lefthook.yml`, `mise.toml`,
  `.github/`, `AGENTS.md`, linter/type/coverage configs or thresholds unless the task explicitly asks for it.
- Use only tools from the approved technology stack (`$TECHNOLOGY_STACK_ROOT`,
  authoritative list: `09-authoritative-platform-technology-stack.md`). Never offer or use insecure
  options. If a needed tool is missing from the stack, stop and ask the operator what tool or
  software to use — never substitute an unapproved tool on your own. In autonomous sessions,
  always file a GitHub issue on the repo recording the missing tool and the blocked work.
- Suppressions (`noqa`, `type: ignore`, `nolint`, `#[allow]`, `biome-ignore`, `@ts-ignore`, `nosec`, …)
  only as a last resort and always with an inline `reason: <why>` on the same line. Prefer fixing the code.
- Never delete, skip or `.only` tests to get green. A skip needs an inline `reason:`.
- Change dependencies only through the package manager (`uv add`, `cargo add`, `go get`, `pnpm add`)
  and commit the updated lockfile.
- Never commit to the base branch. Never post merge statuses yourself (`signoff` via `gh signoff` or
  `gh api …/statuses`, `review`), `gh pr merge`, `gh pr review --approve`. Never touch `.git/aidoc-ci/`
  (review/sync state), and never run `task review -- --reset` or `task sync -- --reset` (human decisions).
  Carve-out: `task pr-status -- --watch` may re-arm auto-merge (github) or merge on
  observed green (gitea) once the required checks are green — you still never merge by hand.
- Never force-push (`--force`, `--force-with-lease`, `+refspec`) or rewrite pushed history.
- Never write real credentials anywhere in the repository.
- Name branches `feature/<topic>` or `fix/<topic>`: integration PRs are accepted only from `feature/*`,
  `fix/*`, `dependabot/*`, `renovate/*` and the `staging` back-merge (`chore/`, `docs/`, `ci/` are refused;
  `task ship` and `task review` check it before pushing).
- When working in parallel with other agents, use your own git worktree
  (`git worktree add ../<repo>-<task> -b feature/<task>`), then run `task setup` there.
<!-- aidoc-local-flow-ci:end -->

## Per-repo governance — where state lives

| Surface | Path |
|---|---|
| Handoff | Not adopted — GitHub issues + `plans/NAME-PLAN.md` |
| TODO / backlog | Not adopted — GitHub issues |
| Decisions | docs/sdd/05_ADR/ |
| Plans | plans/ |
| Changelog | Not adopted — GitHub Releases + docs/sdd/09_CHG/archive/ |
| Roadmap | Not adopted — GitHub Milestones / Issues + `plans/*-PLAN.md` |
| SDD Graph | `docs/sdd/graph/` (native property-graph slices; validated via `task sdd:graph-check`) |
