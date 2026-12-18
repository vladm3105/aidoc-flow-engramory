---
name: wrap-session
description: >-
  Use when the current work thread is finished or the user explicitly asks to wrap. Synchronize and validate governed documentation (docs/, docs/seed/, docs/sdd/), update platform-paperclip tasks (pc-task-*), SDD/plan status, Engramory memory, and remote PR/mirror state declared by the active repository. No GitHub/Gitea issues.
---

# Wrap session

A wrap transfers completed work and remaining state to the repository's declared
owners. **All engineering issues and tasks live exclusively in `platform-paperclip`
(`pc-task-*`)** — never create or update issues on GitHub or Gitea.

## 1. Confirm this is a wrap point

Wrap when the thread is finished, the user asks to wrap, or an authorized merge
finishes the thread. Do not wrap an unfinished task; use `context-handoff` when
context is running out mid-task.

A merged stage in a tightly coupled staged set may refresh continuity and then
continue in-session. The discriminator is whether the thread is finished, not
whether a commit or PR exists.

## 2. Read the repository declaration

Open the repository's `AGENTS.md` and identify:

- Paperclip task tracker (`platform-paperclip`, `pc-task-*`) and completion state;
- SDD / `IPLAN` / `CHG` state surfaces;
- changelog policy (GitHub Releases + `09_CHG/archive/`, no `CHANGELOG.md`);
- Engramory memory policy (`memory_add` / `aiops_task_distill_engramory`);
- Gitea-primary remote persistence, merge, and one-way GitHub backup mirror rules (`gitea/{dev,staging,main}` -> `task mirror` -> `github/{dev,staging,main}`);
- authorization for every external write.

Where no surface is declared, skip it. Never create ad-hoc markdown handoffs
(`HANDOFF.md`, `TODO.md`, `ROADMAP.md`) or GitHub/Gitea issues.

## 3. Verify accumulated status

Use evidence collected during the session and refresh only the state that can
have changed:

```bash
git status --short
git log --oneline -5
uv run aiops-harness paperclip get <pc-task-id> --json   # when a pc-task-* tracks the work
```

Read back relevant PR, mirror, and Paperclip task state. Distinguish:

- committed, pushed, merged, mirrored (`HEAD == gitea/dev == github/dev`), and deployed;
- passing tests from tests not run;
- verified facts from assumptions;
- current-session changes from pre-existing worktree changes;
- post-merge branch & worktree hygiene (`[I-02]`): if a PR was merged during the session, confirm the local base branch (`dev`) was fast-forwarded, any task worktree was removed first (`git worktree remove` before `git branch -D`), the merged local and remote feature branches were deleted, and remote-tracking refs were pruned (`git fetch --prune gitea && git fetch --prune github`);
- audit related incident or `[auto-revert]` sibling tasks (`aiops-harness paperclip list --env stage`) touched during the session: if root-cause remediation is verified live and required human consent (`approver_type == "human"`, `approved == true`) is already recorded on read-back, post the `## Implementation & Closure Report` (`--type raw`), transition to `Resolved`, and distill rather than leaving them in `InGiteaCI`;
- documentation-first & SDD-first sync: verify whether session changes require documentation updates, creation, or recreation (executed in Section 4 below).

Do not sweep unrelated changes into the wrap.

## 4. Synchronize and validate documentation

Ensure governed documentation matches the session's code, config, and architectural changes before closing out:

1. **Detect drift and coverage gaps:**
   - If new files were created, stage intent-to-add (`git add -N .`) so drift checks include them.
   - Run `uv run aiops-harness docs check-drift` and `uv run aiops-harness docs lint --strict --json` (catches dead `watched_paths` globs and frontmatter/chunk errors; note `aiops-harness docs lint <path> --strict` accepts only one path per invocation, so run it individually per touched doc when linting explicit files).
   - Cross-check `git diff --name-only` (including `.agents/skills/` and `.aidoc/learning/` updates) and `grep` the owning repo's `docs/` (plus `.aidoc/hybrid-ci/docs/` in `aiops-harness`) for modified or retired CLI commands, flags, policy rules, contracts, or deployment paths not yet covered by `watched_paths` so operational runbooks never retain retired instructions, distinguishing live drift from historical milestone citations before editing.
   - **Multi-repo feature/epic Plane-B audit:** Before resolving any parent epic or multi-repo feature, run `git grep` against `docs/` in *every* touched repository (not only `README.md`) to confirm index, architecture/ontology, security, CLI, and deployment runbooks reflect all shipped changes and pass `uv run aiops-harness docs lint --strict --json` (or queue linked doc `pc-task-*` PRs first).
   - **Agent governance & CLI surface parity:** Whenever a session ships new CLI subcommands, approval/shipping workflows, or cross-repo governance policies, audit (a) `.agents/AGENTS.block.md`, `AGENTS.md`, `antigravity-plugin/rules/AGENTS.md`, and touched spoke `AGENTS.md` canon blocks/invariants, (b) affected skills under `.agents/skills/*/SKILL.md` (e.g., `ship-it`, `verified-planning`, `stage-oci-cutover`), and (c) `docs/CLI_AND_MCP_RUNBOOK.md` in `aiops-harness`.
   - **Host-level `~/.gemini/config/` boundary:** Inspect `~/.gemini/config/GEMINI.md` read-only when global rules may be affected, but never attempt to edit files outside the workspace sandbox (`SANDBOX.ESCAPE`). Instead, verify whether `~/.gemini/config/plugins/aiops-harness/{rules,skills}` symlinks are already current via `diff -q` and, if `GEMINI.md` needs a mirror update, include the exact copy-paste Markdown snippet in the wrap report.
2. **Remediate (Update, Create, or Recreate):**
   - **Update** existing Plane-A (`docs/seed/`, `docs/sdd/`) or Plane-B (`docs/`) documents when contracts, behavior, or `watched_paths` changed, and refresh `last_verified` (split `> 450`-word index/table sections into H3 subsections to satisfy `DOC-CHUNK-001`).
   - **Create** new governed docs when the session introduced a new service, subsystem, runbook, or ADR with no covering doc — use `aiops-harness docs scaffold` (Plane-B) or `sdd_scaffold` (Plane-A), enforcing 9-key frontmatter (`DOC-FM-000`), `<= 450` words per H2/H3 section, and no deictics (never create ad-hoc `HANDOFF.md`, `TODO.md`, or `ROADMAP.md`).
   - **Recreate** heavily drifted or superseded docs from current ground truth when incremental patching would leave stale architecture or contradictory steps (archiving superseded records per repository policy).
   - **Refresh derived outputs** when tracked by the repository: run `uv run aiops-harness docs export-llms` if `llms.txt` / `llms-full.txt` are committed, and `uv run aiops-harness audit-check --json` whenever `docs/audits/` changed.
3. **Branch-state guardrail:**
   - **Pre-merge (active feature branch):** Apply documentation updates inline and include them in the branch before `task review` / `task autoship`.
   - **Post-merge (already on `dev`):** Never edit directly on `dev`. Open a follow-up docs branch/PR or queue a linked `pc-task-*` (`aiops_paperclip_queue_todo`) citing the drift output so no gap is silently dropped.
4. **Re-verify:** Re-run `docs lint --strict --json` and `docs check-drift` until green (or record the linked `pc-task-*` for any deferred doc follow-up).

## 5. Update each declared owner once

Apply the carrier rule:

| Fact | Owner |
|---|---|
| shipped change | `docs/sdd/09_CHG/archive/` & GitHub Releases |
| architecture decision | `docs/sdd/05_ADR/` or `plans/PLAN-NNN_<slug>.md` |
| gotcha or hard-won reason | Engramory harness memory |
| convention or procedure | repository docs (`docs/`, `.agents/`) |
| remaining task or decision | `platform-paperclip` (`pc-task-*`) |
| commit history | git + PRs |

For a completed **`platform-paperclip`** task (`pc-task-*`): run
`task review -- --issue <pc-task-id>` so `task autoship` (agent-only shipping;
use `aiops-harness paperclip request-approval <pc-task-id> --env stage` if
policy warnings require human Paperclip sign-off first) emits the
`Closes: pc-task-<id>` PR trailer (or `Refs: pc-task-<id>` for partial progress),
which advances Paperclip state automatically via the forge webhook. Keep a
partially advanced task open with a concise progress notice instead of resolving it.

**Closure report (mandate).** When a Paperclip task (`pc-task-*`) is resolved
or merged, post an Implementation & Closure Report as an execution notice via
`aiops_paperclip_post_notice` / `aiops-harness paperclip post-notice <pc-task-id> --type raw`,
and read back via `aiops-harness paperclip get <pc-task-id> --json`:

```markdown
## Implementation & Closure Report
- Objective: <pc-task-id + what was asked>
- Gap triage: <each sub-gap: fixed / deferred-with-pc-task / out-of-scope>
- Code manifest: <files changed + why each>
- Verification: <commands run + results, incl. gate evidence>
```

Also when Paperclip tracks CHG/IPLAN or task execution: attach SHA-256 receipts
(`aiops_paperclip_record_artifact`), queue remaining discovered TODOs as linked
tasks (`aiops_paperclip_queue_todo`), update state (`aiops_paperclip_update`)
when not already transitioned by PR merge webhook, distill the completed task
history into Engramory (`aiops_task_distill_engramory` / `aiops-harness paperclip distill`),
remove any untracked `.aidoc/engramory` directory left in the working repo before
checking `git status --short`, and run `aiops-harness audit-check --json` whenever `docs/audits/` changed.
Use exact CLI flags and lock endpoints: `paperclip submit "<title>" --desc "<text>"`,
`paperclip post-notice <id> --type <type> --message "<text>"`,
`paperclip checkout <id> --agent <agent-id>`, `paperclip request-approval <id> --reason "<text>"`,
and `POST` / `DELETE /api/v1/locks/deploy-slot` (for Stage deploy locks:
`DELETE .../locks/deploy-slot/<slot_name>?holder_agent_id=<id>`).
Ensure `execution_model` attribution is populated via `--execution-model` or
`PAPERCLIP_EXECUTION_MODEL` (fallback: `AIOPS_EXECUTION_MODEL` / `PAPERCLIP_GENERATOR_MODEL`)
on `paperclip submit` and `paperclip checkout` (`--execution-model ""` to opt out);
`execution_agent_uid` is strictly server-verified from Steward `warrant_jws` claims.
Before reporting any merged `yellow`-tier task in `InGiteaCI` (`approved == null`) as needing Paperclip UI closeout, run `POST /api/v1/issues/<id>/judge-evaluate` (`resolve_on_approve: true`, `generator_models: ["<concrete-model>"]` such as `["gemini-2.5-pro"]` — never a generic family alias, `ci_passed: true`, `commit_sha`, `gitea_pr_number`, `changed_paths`), confirm `state == "Resolved"` via `paperclip get --env stage --json`, and distill; reserve UI closeout strictly for `EscalatedToHuman` tasks locked by `INV-PC-09` (`LOCKED_OR_TERMINAL_STATES`). When sourcing `/dev/shm/paperclip-stage-operator.env` in shell scripts, use `set -a && . /dev/shm/paperclip-stage-operator.env && set +a`.

Before writing Engramory memory directly (`memory_add`), use `recall`
(`memory_search`); update or promote an existing memory rather than creating a
duplicate. When shipping new operator/agent CLI or API workflows (not only incident gotchas), verify via `memory_search` that a searchable Stage Engramory procedural note covers the new commands, endpoints, and guardrails—adding one if absent. When L2 memories recalled at `SessionStart` helped or misled the
session, record retrieval feedback via `aiops-harness learn feedback --last --outcome useful|not_useful|harmful`
(non-`kb-ret:*` hits only).

## 6. Write the declared handoff

If the session spans an `IPLAN` or ongoing `pc-task-*`, record resumable state
for one fresh reader on the Paperclip task notice (and `IPLAN-NN.swf.yaml`
`session_handoff` where applicable):

1. completed work with stable identifiers (`pc-task-*`, PR number, commit SHA);
2. verified current state;
3. blockers and what clears them;
4. the next actionable `pc-task-*` item or Paperclip query;
5. explicit assumptions and what was not changed.

Keep history out. Read the Paperclip task back after updating (`paperclip get`).
Transfer custody to the next task before resolving a predecessor.

## 7. Persist and verify

Commit or push wrap changes only when requested or authorized by repository
policy. Capture the commit identifier after committing, then verify that the
intended remote contains it (`gitea/dev` and `github/dev`). A local commit,
command URL, or successful exit code is not proof of remote persistence.

If the wrap spans repositories, verify each independently. Do not claim a clean
tree if pre-existing changes remain; name them as untouched.

## 8. Final report

Return:

- completed work and stable identifiers (`pc-task-*`, commit SHAs, PRs);
- documentation sync: docs created, updated, or recreated, `docs lint` / `docs check-drift` verdicts, and any deferred doc `pc-task-*` IDs;
- verification commands and results;
- Paperclip, CHG/IPLAN, Engramory memory, and handoff updates actually made (with read-back);
- remote persistence & mirror status;
- remaining work and blockers;
- surfaces skipped because they were undeclared or unauthorized.

After a finished thread, start unrelated work in a fresh top-level session.
