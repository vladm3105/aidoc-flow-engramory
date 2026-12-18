---
name: start-session
description: >-
  Use at the beginning of a working session or when asked what to do next. Reconstruct ground truth from the repository-declared handoff, platform-paperclip tasks (pc-task-*), and PRs, verify claims, select work, and update state only when authorized. No GitHub/Gitea issues.
---

# Start session

A handoff records the previous session's belief before its last actions settled.
Treat it as a lead and reconstruct current state before choosing work.

## 0. Multi-Session Conflict & Safety Pre-Flight Gate

Because multiple `agy` CLI and Antigravity App/IDE sessions operate concurrently on shared repositories and Stage infrastructure, **run this read-only 4-signal conflict check BEFORE checking out a task, creating/editing a worktree, modifying code, or starting a deployment** (required for every mutating or implementation task):

1. **Active Antigravity App/IDE/Hub Sessions:** When `$ANTIGRAVITY_LS_ADDRESS` and `$ANTIGRAVITY_CSRF_TOKEN` are set, query non-archived conversations via `ConversationService/ListConversations`:

   ```bash
   curl -sS -X POST "http://$ANTIGRAVITY_LS_ADDRESS/product.v1.ConversationService/ListConversations" \
     -H "Content-Type: application/json" \
     -H "Connect-Protocol-Version: 1" \
     -H "x-antigravity-csrf-token: $ANTIGRAVITY_CSRF_TOKEN" \
     -d '{"pageSize": 25, "includeArchived": false}'
   ```

   Inspect every conversation other than `$ANTIGRAVITY_CONVERSATION_ID` where `state.runState == "RUN_STATE_RUNNING"` or `state.updateTime` is recent (last ~60 minutes, since an `IDLE` session may be mid-plan or awaiting approval). If `annotations.title` or `state.summary` overlaps the target repo, service, plan, or subsystem, inspect the tail of `~/.gemini/antigravity/brain/<conversation-id>/.system_generated/logs/transcript.jsonl` (read-only) to confirm exact repos, branches, and files in flight.
2. **Active `agy` CLI Sessions:** Inspect running terminal CLI processes and active/newest CLI conversations (`--sort age` prints oldest-first):

   ```bash
   ps -eo pid,tty,etime,args | grep -E "[a]gy " | grep -v -- "--hub"
   agy conversations list --sort age --limit 0 | grep -E "STATUS|active"
   agy conversations list --sort age --limit 0 | tail -n 10
   ```

3. **Target Git Repos, Worktrees & Open PRs/CI:** For each target repo `<repo>`, inspect active worktrees, sibling worktrees, dirty status, fresh upstream commits, open PRs, and active CI/deploy runs (especially serialized `platform-stage-ops` `deploy-stage.yml`):

   ```bash
   repo_root=$(git -C <repo> rev-parse --show-toplevel)
   git -C "$repo_root" worktree list
   ls -d "${repo_root}-"* 2>/dev/null || true
   git -C "$repo_root" status --short
   git -C "$repo_root" fetch gitea dev && git -C "$repo_root" log --oneline -5 gitea/dev
   task -d "$repo_root" pr-status -- --json || true
   # Open Gitea PRs & serialized Stage deploy runs (when GITEA_TOKEN is sourced):
   curl -sS -H "Authorization: token $GITEA_TOKEN" "https://gitea.int.aiops-flow.io/api/v1/repos/<owner>/<repo-slug>/pulls?state=open&limit=20"
   curl -sS -H "Authorization: token $GITEA_TOKEN" "https://gitea.int.aiops-flow.io/api/v1/repos/<owner>/platform-stage-ops/actions/runs?limit=10"
   ```

4. **Stage Paperclip Active Custody (`--env stage`):** Query active leases before touching code or claiming a task:

   ```bash
   uv run aiops-harness paperclip list --env stage --repo <repo-slug> --json
   uv run aiops-harness paperclip list --env stage --project-slug <project-slug> --sub-project <repo-slug> --json
   uv run aiops-harness paperclip get <pc-task-ref> --env stage --json
   ```

   `<pc-task-ref>` accepts all 5 Paperclip reference forms (`pc-task-*`, `tk-<hex>`, `AIOPS-*`/`BLOCAL-*`, UUIDv7, or unambiguous `>=6-hex` prefix). Flag any task already in `CheckedOut`, `InProgress`, `InGiteaCI`, or `BlockedOnApproval` touching the same repo/sub-project, module, shared contract, migration, or cutover train.

5. **Safety Verdict Matrix (Never Silently Overwrite Peer Work):**
   - **CONFLICT / UNSAFE — STOP & REPORT:** If another active or recently active session, Paperclip lease, dirty checkout/worktree, or unmerged PR/deploy overlaps the **same task, same files/symbols, shared schema/interface/migration, or serialized `platform-stage-ops` deploy lane**, **DO NOT** edit files, touch that worktree, steal its Paperclip lease, or stack a conflicting PR. Report exact conflict details (session ID, title, `runState`, Paperclip `pc-task-*`, worktree/branch/PR, and overlapping scope) and wait for explicit direction or pick a strictly non-overlapping task.
   - **DISJOINT / SAFE WITH ISOLATION:** If peer sessions are in **other repos** or **strictly disjoint files/subsystems** (no shared contract/migration/deploy overlap), proceed **only inside a dedicated isolated git worktree** on a dedicated branch off `gitea/dev` (`repo_root=$(git -C <repo> rev-parse --show-toplevel) && git -C "$repo_root" worktree add -b <branch> "${repo_root}-<task>" gitea/dev` — never edit the shared primary checkout in place), take Paperclip custody immediately (`paperclip checkout` / `InProgress` notice) so peer sessions see your lock, and run merge-only `task sync` against fresh `gitea/dev` before `task review` / `task autoship` to preserve newly merged peer code.
   - **CLEAR:** Take Paperclip custody first, then continue to Section 1.

## 1. Read the repository declaration

Open the active repository's `AGENTS.md` and determine its declared:

- task tracker (`platform-paperclip`, `pc-task-*`; **no issues or tasks on GitHub or Gitea**);
- handoff and in-progress mechanism (`docs/sdd/08_IPLAN/` + Paperclip checkout lease);
- merge and release state sources (GitHub / Gitea PRs, `task mirror`, Releases);
- authorization for Paperclip, commit, or remote writes.

Do not invent a GitHub/Gitea issue backlog for any repository in the ecosystem. If
no explicit handoff file is declared, use recent commits, open **`platform-paperclip`**
tasks (`pc-task-*`), and open PRs, and state that the state was derived.

Enforce **Documentation-First & SDD-First continuity** at session open:

- Read `docs/seed/00_index.md`, `docs/modules/`, `docs/sdd/`, and `plans/` (and run `aidoc_slice_context` / `aiops-harness sdd slice-context` when picking up an SDD slice or IPLAN task, plus `aiops_paperclip_list` / `aiops_paperclip_update` against `platform-paperclip`; also check `docs/audits/` for unclosed findings if preparing a release) to reconstruct architectural ground truth before proposing or editing code.
- If the repository is a new/greenfield project lacking `docs/seed/00_index.md`, route work immediately to `sdd-seed` and `verified-planning` to establish the Tier-1 Seed documentation (`architecture/`, `adr/`, `agent-surface/`) and `PLAN-001` before writing application code.

## 2. Read without inheriting

For a file handoff, read the declared file. For Paperclip-tracked work, identify
current in-progress and prioritized `pc-task-*` items (`aiops_paperclip_list` or
`aiops-harness paperclip list --repo <slug> --json`). Zero open tasks is not
automatically an error: inspect recent resolved/auto-merged tasks (`paperclip get <pc-task-id>`)
and recent PRs before concluding state is missing.

Extract claims, not conclusions:

- what supposedly shipped;
- what remains in progress;
- blockers and their clearing conditions;
- the proposed next task (`pc-task-*`);
- assumptions explicitly marked unverified.

## 3. Re-verify current state

Use primary evidence:

```bash
git status --short
git log --oneline -5
uv run aiops-harness paperclip list --repo <repo-slug> [--project-slug <project-slug>] [--sub-project <repo-slug>] --json
uv run aiops-harness paperclip get <pc-task-ref> --json  # inspect active/candidate task (5 ref forms)
gh pr list --state open --limit 20                       # open code PRs on GitHub forge
```

Check relevant PR state, merge commit, deployed version, tests, and cited files
as needed. Distinguish merged from deployed. Record contradictions between prior
handoffs/notices and current evidence.

Run the shadowing detector in the repo being worked, so a same-name project
skill or undeclared project agent is caught at session open rather than by
accident later (pass `--check-remote` after a fetch when a hit needs a
COMMITTED-vs-LOCAL classification):

```bash
~/.agents/scripts/check-skill-shadowing.sh [repo-path]
# exit 0 clean; 1 collision defect; 2 incomplete scan or usage error
```

(Export `AGENTS_CONFIG_DIR` first when the global copy lives elsewhere —
`~/.agents` is the default root, not the only one.)

Adopt an open PR before selecting unrelated work when it is clearly the active
thread. A stale proposal in a spent notice or handoff never outranks current
repository state.

## 4. Select and take custody

**Paperclip-First Execution Gate:** No execution tasks without Paperclip tasks. If requested or newly identified non-trivial work has no existing `pc-task-*` on **stage** `platform-paperclip` (`--env stage`), search first (`aiops-harness paperclip list --env stage --repo <repo-slug> --json`), submit it (`aiops-harness paperclip submit --env stage` following `submit-feedback`), and read it back (`aiops-harness paperclip get <pc-task-id> --env stage --json`) **before** allocating worktrees or starting implementation. Keep proper and actual status on the task during and after execution (`CheckedOut`/`InProgress` -> `Resolved`/`AutoMerged`/`Blocked`/`Cancelled`) with read-back verification.

Choose one bounded task (`pc-task-*`) from `platform-paperclip`. State why it is
next and what evidence makes it actionable.

Where the task records a finding's origin, a `real-use` item — one a real
project hit while doing its own work — outranks a `review` item that was found
by looking. Take the `real-use` item first, or state which of exactly two
conditions applies: the `review` item blocks the `real-use` fix, or no
`real-use` item is actionable. Those two are exhaustive. Origin is not
severity — that a `review` item feels more urgent is not one of them.

Only when authorized, take custody in `platform-paperclip` via
`aiops-harness paperclip checkout <pc-task-id>` (or `aiops_paperclip_update`)
and read back with `paperclip get <pc-task-id> --json`. Pass `--execution-model`
(or set `PAPERCLIP_EXECUTION_MODEL`, with fallback to `AIOPS_EXECUTION_MODEL` /
`PAPERCLIP_GENERATOR_MODEL`) on `paperclip submit` and `paperclip checkout` to
record execution-model attribution; when running under a Steward `warrant_jws`,
`execution_agent_uid` is verified server-side from warrant claims (never send or
spoof it). Transfer custody before
closing or superseding a predecessor task; closing first creates a gap where
neither surface owns the work.

Do not modify a handoff merely to show that it was read. Close or supersede it
only when the repository declares that lifecycle and the work it carried has
been picked up or replaced.

## 5. Recall relevant memory

After selecting the task, use `recall` (`memory_search`) with that task as its
query. Memory can add standing constraints, but live source, Paperclip state,
and repository governance remain the authority.

## 6. Report

Return:

- verified current state;
- contradictions or unresolved assumptions;
- selected task and its `pc-task-*` identifier;
- state changes made, with read-back confirmation;
- the immediate next action.

If the agent has open questions during session pickup or execution:
1. **Generate 3 Recommendations per Open Question:** Provide **3 distinct recommendations/options** for each question with clear rationale and trade-offs.
2. **Review & Score (1 to 5):** Critically review the generated recommendations and **score each from `1` to `5`** based on **best practices** (platform standards, security, SDD/EaC compliance, maintainability) and **practical use** (operational simplicity, execution feasibility, blast radius), where a higher score is better (`5` = best), and highlight the top-scored recommendation.
3. **Use the Highest-Scored Recommendation & Continue:** Apply the recommendation with the highest score and continue without asking an operator.

Do not begin implementation until this pickup is complete.
