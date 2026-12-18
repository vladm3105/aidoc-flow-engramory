---
name: ship-it
description: >-
  Watch required CI checks and drive autonomous PR merge-on-green across Gitea-Primary Promotion (`dev -> staging -> main` on Gitea via `task autoship` / `task autopromote` + `.gitea/workflows/auto-merge.yml`) and one-way GitHub backup (`task mirror`), with explicit opt-in Split-Forge (`PROMOTION_FORGE=github`) support. Never invoke raw `gh pr merge` directly where harness guardrails apply; clean up worktrees strictly before deleting branches (`[I-02]`).
# Edit/Write and the git merge/commit/add/push verbs are scoped by §§1.1/2.1,
# not by this list: conflict resolution and fixes stay on the PR's branch,
# and anything the PR does not own ends the loop (bail-out).
allowed-tools: >-
  Bash(task autoship:*) Bash(task autopromote:*) Bash(task ship:*) Bash(task -x pr-status:*) Bash(task mirror:*) Bash(task sync:*) Bash(task cleanup:*) Bash(gh pr view:*) Bash(gh pr checks:*) Bash(git rev-parse:*) Bash(git worktree:*) Bash(git branch:*) Bash(git fetch:*) Bash(git checkout:*) Bash(git pull:*) Bash(git merge:*) Bash(git commit:*) Bash(git add:*) Bash(git push:*) Read Edit Write
metadata:
  mined-from: netresearch/git-workflow-skill v1.23.0 (MIT AND CC-BY-SA-4.0), 2026-08-12
---

# Ship it

The stretch between "PR is open" and "PR is merged" had no owner: `wrap-session`
starts *after* the merge, and the skill that gets you *to* the PR stops at
opening it. This is that stretch, and nothing else.

## 0. Precedence, and one seam worth knowing

| File | Owns | Beats |
|---|---|---|
| `<repo>/AGENTS.md` | the **authorization and declaration** — whether agents may auto-merge, merge convention, protected branches, who may merge | global defaults |
| global `AGENTS.md` | global safety carve-outs | this skill |
| this skill | the **mechanism** — how to watch, what "green" means, how to merge | — |

If this file and the global `AGENTS.md` disagree, the policy wins and the
disagreement is a defect **here**.

**Gitea-Primary Promotion and Harness Guardrail Routing First.**
In `aiops-harness` repositories, **NEVER run raw `gh pr merge` directly** — `PreExecutionShellGuard` (`aiops_harness/execution/guard.py`) blocks raw `gh pr merge` commands. Route all autonomous deliveries through canonical Taskfile/harness controls:

- **Gitea integration (`dev`, default remote `gitea`):** Ensure the branch is fresh against `gitea/dev` via merge-only `task sync` (`REQUIRE_FRESH_BASE=1` refuses stale `task review` and `task autoship`; never rebase pushed commits or force-push). All tasks MUST be shipped by the agent via `task review` + `task autoship` (never ask a human operator to run `task ship`). Wait/merge on green via `task -x pr-status -- --watch` or server-side `.gitea/workflows/auto-merge.yml` (posts `signoff` + `review` onto `merge_commit_sha` and deletes the merged feature branch). If policy warnings (including protected config edits) or test deletions require approval, invoke Stage Paperclip's independent LLM reviewer/judge gate via `aiops-harness paperclip review-evaluate` (which calls `POST /api/v1/issues/<pc-task-id>/review-evaluate` with `404`/`405` fallback to `/judge-evaluate`, passing `"generator_models": ["<family>"]` as a plural array plus `ci_passed` and `changed_paths`; `check-approval` and `lib.sh` accept both `llm_reviewer` and `llm_judge` on `yellow`-tier tasks); use `aiops-harness paperclip update <id> --plan-ref ... --yellow-review-tier ... --generator-model ... --env stage` to stamp plan metadata and `aiops-harness paperclip post-notice <id> --message "<text>" --env stage` for notices (no positional message or `--agent` flag); if escalated to `BlockedOnApproval` / `EscalatedToHuman`, obtain human approval in Paperclip UI or via TTY-gated operator CLI break-glass (`aiops-harness paperclip approve`, see [PAPERCLIP_BREAKGLASS_APPROVAL_CLI_RUNBOOK.md](../../../docs/PAPERCLIP_BREAKGLASS_APPROVAL_CLI_RUNBOOK.md)) and then re-run `task autoship` (for upfront plan envelopes under `PLAN-015`, use UI `/approve-plan`, TTY-gated break-glass `aiops-harness paperclip approve-plan`, or autonomous 2-of-2 LLM-Operator `aiops-harness paperclip request-plan-approval [--wait-veto]`, managing any cancelable `plan_approval_gate` HOTL veto window via UI or TTY-gated `aiops-harness paperclip veto-window approve-now|veto`).
  - **Worktree & Hub-Parity Guardrails:** Always wrap env sourcing in `set -a && . ~/.config/environment.d/aiops-stage.conf && set +a` (plain `source` leaves variables unexported to `.ci/bin/review` subprocesses). For repos whose tests reference sibling repos via `../` (e.g. `aiops-flow` -> `../aiops-edge-runner/src`), place the feature worktree as a sibling (`../<repo>-<slug>`) rather than under `.worktrees/`, and run `rm -rf .venv` after any `git worktree move` so `uv` regenerates valid shebangs. In **`aiops-harness` self-worktrees**, `Taskfile.yml` binds `AIOPS_HARNESS_ROOT` to `{{.ROOT_DIR}}` and `.ci/bin/lib.sh` prefers the active harness worktree over any ambient `AIOPS_HARNESS_ROOT` (unless `AIOPS_HARNESS_FORCE_ROOT=1`); still `unset PAPERCLIP_BEARER_TOKEN PAPERCLIP_API_TOKEN` AND **prepend `<worktree>/.venv/bin` to `PATH`** (never rely on a stale main checkout `.venv/bin`, which can lack newer `paperclip check-approval` subcommands) before running `task review` or `task autoship` (exporting Stage tokens into pytest breaks `test_openbao_env_file_mode_0600_resolves_paperclip_token`), and set `PAPERCLIP_ISSUE_CMD='<worktree>/.venv/bin/aiops-harness paperclip get --env stage'` (or `'uv run --project <workspace-root>/aiops-harness aiops-harness paperclip get --env stage'`, invoked via `bash -c` in `paperclip_issue_text()` in `.ci/bin/lib.sh`, reusing `OPENBAO_ENV_FILE=/dev/shm/paperclip-stage-operator.env`) for `--issue pc-task-*`. Before syncing `AGENTS.md` or diagnosing hub-parity test failures, verify `git -C "$AIOPS_HARNESS_ROOT" rev-list --left-right --count HEAD...gitea/dev` — never downgrade a spoke's `AGENTS.md` against a behind-`gitea/dev` local `aiops-harness` checkout (use a clean detached `aiops-harness` worktree at `gitea/dev` if local `aiops-harness` has uncommitted work).
- **Gitea-Primary Promotion & One-Way GitHub Backup (`staging` and `main`, `PROMOTION_AUTONOMOUS="staging main"`):** Open one-hop promotion PRs (`dev -> staging -> main`) directly on Gitea via `task autopromote -- <branch>`. Server-side `.gitea/workflows/auto-merge.yml` verifies exact-SHA status checks (`verify`, `verify-source` with Ed25519 attestation in `refs/notes/gitea-verify`) and merges via `--merge` (NEVER `--squash`, and setting `delete_branch_after_merge: false` so `dev` and `staging` survive). Afterward (or on cadence), run `task mirror` to push a one-way offsite backup (`dev`, `staging`, `main`, `v*` tags, `refs/notes/gitea-verify`) to `github` without blocking promotions (`MIRROR_GATE_ON_PROMOTE=0`). When a repo explicitly opts into Split-Forge (`PROMOTION_FORGE=github`), promotion PRs route to `.github/workflows/auto-merge.yml`.
- **Standalone non-harness GitHub repos only:** Only where `aiops-harness` guardrails do not apply and the remote is pure GitHub (`gh repo view`), use `gh` commands below directly. For internal Gitea execution PRs managed by `platform-temporal` `ExecutePaperclipTaskWorkflow`, Temporal handles SHA-bound CI and SoD gate reconciliation directly via `gitea_activities.py`.

**The seam with `superpowers:finishing-a-development-branch`.** Where that
plugin is installed, its rationalization table states the same rule
(*"Integration is your human partner's decision. Present the menu and wait."*);
the table below governs the same moments with or without it. It is not in
conflict with merge-on-green — it governs a **different moment**:

| Moment | Governed by |
|---|---|
| implementation done; choose an integration route (merge locally / open a PR / leave it) | `finishing-a-development-branch` — present the menu, wait |
| a PR of yours is open and its checks are running | the repo's explicit auto-merge rule, if any — otherwise wait for user direction |

Read them as sequential, not competing. **Merge-on-green does not authorize
merging locally without a PR** — it presupposes an open PR and passing required
checks. Do not use this skill to skip the menu.

## 1. Watch the checks

**Read `mergeStateStatus` first — before any check rollup.** It is the only field
that sees a **missing required review**: `BLOCKED` ends the question regardless
of what the checks say, and no check-rollup field reports it.

```sh
gh pr view <N> --json mergeStateStatus --jq .mergeStateStatus   # CLEAN / BLOCKED / BEHIND / UNKNOWN / DIRTY / UNSTABLE / DRAFT / HAS_HOOKS
```

`BLOCKED` → the PR is not mergeable yet; find out whether it is checks or review
before reading any colour. `DIRTY` → §1.1 — a conflicted PR is not red CI.
`UNSTABLE` → required checks are failing — §2.1 red loop, never merge failing.
`DRAFT` → stop unless the draft state is intended. `HAS_HOOKS` → commit-status
hooks outstanding — wait and re-read like `UNKNOWN`. Then watch:

```sh
gh pr checks --required --watch          # required checks only, blocks until they settle
gh pr checks --json name,state,bucket,workflow --jq '.[] | select(.bucket!="pass")'
```

Three things that make "green" a claim rather than an observation:

- **`--required` is the whole point.** Merge-on-green is worded *"all **required**
  checks pass"*. A repo with advisory or optional checks will show red or pending
  entries that do not gate the merge, and — worse — a repo whose important check
  is *not* marked required will look green when nothing verified anything.
  Check which is which before reading the colour.
- **`bucket`, not `state`.** `gh` normalises `state` into `pass` · `fail` ·
  `pending` · `skipping` · `cancel`. **`skipping` is not `pass`** — a required
  check that was skipped has verified nothing.
- **Exit code 8 means pending**, not failure. Do not read a non-zero exit as red.

**A zero-length rollup is a case to name, not a silence to fill.** `checks == 0`
means one of three things — no CI is configured (this repo's own declared
decision, verified in its `AGENTS.md`/workflows) · workflows exist but have not
fired yet on a fresh head (a race — wait and re-read) · the wrong PR/head was
queried. Say which one you are in; "nothing to wait for" is a conclusion only
the first case supports.

**The stale-SHA trap.** After a push, `gh pr checks` can still describe the
previous head. Confirm the checks belong to the commit you intend to merge —
read the head from GitHub on both sides of the watch, never from the local
checkout (which may be another branch or worktree):

```sh
gh pr view --json headRefOid --jq .headRefOid   # before the watch
gh pr checks --required --watch
gh pr view --json headRefOid --jq .headRefOid   # after: must match, else re-read
```

Different → the run you are reading is not the run that matters. Wait, or push
and re-watch. Reporting an earlier run's green as this commit's is a result
that no input can falsify.

### 1.1 DIRTY — the conflict branch, not the red branch

`DIRTY` (`mergeable: "CONFLICTING"`) means the base advanced under the PR —
usually a preceding merge landing first. GitHub **disarms auto-merge** on
entry to this state, so re-arming is part of every resolution. A conflicted
PR is not red CI: do not poll its checks (§1) as if a re-run could fix it.
Detect it with the same read:

```sh
gh pr view <N> --json mergeable,mergeStateStatus --jq '"\(.mergeable) \(.mergeStateStatus)"'
```

**Classify first.** Exactly one of:

| Class | Shape | Action |
|---|---|---|
| **Class 1 — deterministic / additive** | appended registry/changelog rows, adjacent independent edits, import-block additions, formatting alignment | resolve autonomously below |
| **Class 2 — semantic / architectural** | incompatible logic, conflicting schema migrations, security-policy collision, delete-vs-modify, anything unfixable in one attempt | `git merge --abort`, post the conflict finding to the PR, escalate to the human |

**Resolve (Class 1 only), on the PR's branch.** Substitute the repo's
integration branch and remote name (`origin` below is the default):

```sh
git fetch origin <integration-branch> && git merge origin/<integration-branch>
git diff --name-only --diff-filter=U   # unmerged paths, when the merge does not complete cleanly
```

Merge, never rebase: a pushed branch cannot be rebased without `--force`,
and force-push is 🔴 per `approval-gate` — the protocol is zero-force-push
by construction. Combine additive rows keeping order and formatting; keep
both valid independent additions. Then stage, commit, verify with the repo's
declared gate (**never `--no-verify`** — a failing hook is a defect to fix,
not a gate to bypass), and push:

```sh
git add <resolved-files> && git commit -m "chore(ci): merge origin/<branch> and resolve deterministic conflicts"
<repo gate>                            # the repo's declared check, e.g. its local gate script
git push origin <pr-branch>
```

Where a standalone GitHub repository uses native auto-merge, **verify branch protection first, then
re-arm immediately** — GitHub will not do it for you. In `aiops-harness` Gitea-primary (and Split-Forge) repos, **never run `gh pr merge` directly** (`PreExecutionShellGuard` blocks it); use `task -x pr-status -- --watch` or `task autopromote -- <branch>` so `.gitea/workflows/auto-merge.yml` (or `.github/workflows/auto-merge.yml` when `PROMOTION_FORGE=github`) handles check-gated `--merge` (without `--squash` or `--delete-branch`):

```sh
task -x pr-status -- --watch       # Gitea-primary / aiops-harness (preferred)
# Standalone non-harness GitHub repo only:
gh pr merge <N> --auto --merge     # or --squash / --rebase, per the repo (§3)
```

**One-attempt cap.** Conflicts re-emerging after one autonomous resolution
mean the branch is thrashing against a moving base — stop, report, escalate.
Same for any Class 2 file discovered mid-resolution: abort the merge, do not
resolve around it.

### 1.2 Gitea-Primary & Paperclip Judge Guardrails

In `aiops-harness` repositories using `.gitea/workflows/verify.yml` (`paperclip-judge`) and `.gitea/workflows/auto-merge.yml`, inspect the 21 Gitea seams (worktree `AIOPS_HARNESS_ROOT`, `InGiteaCI` transition, active `pc-task-*` first, `PAPERCLIP_GENERATOR_MODEL` SoD, `pr-status` races, incident PR binding, Alpine `runsc` constraints, `auto-merge.yml` reruns, worktree Paperclip auth, post-merge `judge-evaluate` SHA, `ui/` lockfile sync, `feature/*`/`fix/*`/`chore/*` branch prefixes, hermetic test-env unsets, stale `AIOPS_HARNESS_ROOT` `PYTHONPATH` shadowing, `red`-tier sweeper `cns-esc-*` & Plan-Envelope binding, two-hop `task autopromote` on dirty checkouts, `Rubric v3` `plan_ref='missing'` human escalation, pre-approval `git push`, legacy `branch_protections` `HTTP 405` + PR reopen, `release-cutoff` tag collisions + exact path polling + vendored spokes, and pre-existing `github/main` divergence) in [references/gitea-split-forge.md](./references/gitea-split-forge.md) before assuming CI is red or stalled.

## 2. The merge decision — not yours to restate

The active repository must explicitly grant agent auto-merge. If it does not,
stop and ask the user. When it does, apply that declaration plus the global
safety carve-outs as a checklist:

| Carve-out | If it applies |
|---|---|
| the user said wait or hold | stop |
| **CI is red or incomplete** | **report + fix — never merge failing.** This one is a prohibition, not an approval request: no sign-off converts it into a go |
| it is not a PR you opened | stop |
| a repo rule reserves merge for a human | stop |
| you are unsure whether one applies | ask before merging |

`approval-gate` does not tier merging, deliberately — standing authorization is
not self-approval. That reasoning lives in `approval-gate`; do not re-derive it.

### 2.1 When CI is red — the loop the prohibition implies

"Report + fix — never merge failing" is the likeliest branch of the only phase
this skill owns, and it has steps:

1. **Diagnose, then fix on the branch, push, and re-enter §1 from the stale-SHA
   re-check** — the new head means every previous reading is void; confirm
   `headRefOid` before trusting any colour again. Verify concentrically (the
   repo's fast gate before committing the fix, its full gate before pushing),
   and never `--no-verify`: a failing hook is a defect to fix, not a gate to
   bypass.
2. **Bail out when** the same check is red twice after a fix attempt, or the fix
   is non-trivial (it touches things the PR does not own) — stop, report the
   diagnosis and the attempted fix to the human, and leave the PR open.
3. **Context running out mid-loop** → `context-handoff`; its gate matches
   (unfinished thread), and the PR number plus the diagnosis is what the
   successor needs.
4. **Cancelled checks are red here**, not a pass — re-run them before any
   merge decision: `gh run rerun <run-id>` for each cancelled run (find ids
   via the check's URL), then `gh pr checks --required --watch` to re-watch.
   Watching alone never clears a cancelled state.

## 3. Merge and clean up

Use the repo's declared convention — never run raw `gh pr merge` in `aiops-harness` repos, and do not squash promotion branches (`staging`/`main`):

```sh
# Gitea-primary / aiops-harness repos:
task autoship                      # Gitea dev feature PR (auto-merges via .gitea/workflows/auto-merge.yml)
task autopromote -- <branch>       # Gitea staging/main PR (auto-merges via .gitea/workflows/auto-merge.yml --merge)
task mirror                        # Sync one-way backup gitea/{dev,staging,main} + v* tags + notes -> github
# Standalone non-harness GitHub repos only:
gh pr merge <N> --squash --delete-branch     # or --merge (promotions never delete base/source branch)
gh pr view <N> --json state,mergedAt --jq '"\(.state) \(.mergedAt)"'   # read it back
```

**Read the merge back.** A merge command that printed a URL is not proof the PR
merged — the same read-back discipline `submit-feedback` applies to issue bodies.

If the PR body carried GitHub `Closes #N`, GitHub closes the issue — **do not
close it by hand afterwards**. Conversely, on Gitea repos carrying
`Closes: pc-task-*`, Gitea merge does **not** auto-close or distill the task in
Stage Paperclip: leaving merged tasks in `InGiteaCI` skews control-plane state,
blocks parent epic closeout, and holds `safe_to_deploy_stage: false` on
`platform-stage-ops`. Immediately after merge (and live verification for Stage
cutovers), post closure evidence (`POST /api/v1/issues/{id}/comments` or
`aiops-harness paperclip post-notice` with verified CLI flags), transition
`pc-task-*` to `Resolved`, read back `paperclip get <id> --env stage --json`,
and distill into Stage Engramory.

**Post-merge cleanup & hygiene (mandatory).** Immediately after a merge, return
the repository to a clean baseline from the main checkout — a standalone
obligation, not a parenthetical. Substitute the repo's integration branch,
remote name, worktree path, and branch name:

1. `git -C <task-worktree> status --porcelain --untracked-files=all` — the merge
   carried only what was pushed. If this prints anything, the worktree holds work
   the PR did not: **keep the worktree and its branch**, report the listed files
   for an explicit decision, and skip steps 1–3 for it. Otherwise
   `git worktree remove <task-worktree>` — never `--force`, so git itself refuses a
   worktree that turned dirty in between (skip when no worktree was used).
2. `git fetch --prune origin` — prune deleted remote-tracking references.
3. `git branch -D <feature-branch>` — delete the local branch (only after step 1
   removed a clean worktree, or when none was used). `-D`, not
   `-d`: squash merges rewrite commit SHAs, so the ancestry check behind `-d`
   fails on cleanly merged branches (`error: The branch '...' is not fully
   merged`) and agents abort cleanup or leave the branch behind.
4. `git checkout <integration-branch> && git pull --ff-only origin
   <integration-branch>` — fast-forward the integration branch.
5. Verify `git worktree list` shows only the main checkout and `git branch`
   shows no leftover feature branch.

**A PR closed unmerged is a named outcome, not a silent one.** Rejection usually
means the thread is *not* finished: report why it was closed (read the review or
close reason), and wrap only if the thread is actually finished without it.

## 4. Hand off

A merged PR is a wrap point: say so, and run `wrap-session` **in this session** —
the wrap must not wait for a fresh one. `wrap-session` takes it from here.

**This skill never writes a handoff, a changelog entry, or a memory.** If you are
reaching for one of those, you have already left this skill.

## Red flags

| Thought | Reality |
|---|---|
| "CI is green" | Required-green? Optional checks are noise; an unrequired important check is worse than noise. |
| "Checks passed" | On which SHA? Compare `headRefOid` to `HEAD`. |
| "A check was skipped, so it didn't fail" | `skipping` is not `pass`. It verified nothing. |
| "Non-zero exit, so it's red" | Exit 8 is pending. |
| "It's my PR, so I can merge" | Run the four carve-outs. One of them is a prohibition. |
| "The other skill said to wait for the human" | Different moment — see §0. And it does **not** license merging without a PR. |
| "Merged — now I'll close the issue" | `Closes #N` did it. Closing again is a second record. |
| "It printed a URL, so it merged" | Read the state back. |
| "Red — I'll just fix it forever" | Red twice, or a fix outside the PR's scope → stop and report. That is §2.1's bail-out, not persistence. |
| "DIRTY — the checks will settle" | Conflict, not CI. Classify and resolve (§1.1); polling changes nothing. |
| "Rebase, then force-push the fix" | Force-push is 🔴. Merge; the protocol needs zero force. |
| "Hook failed — push with --no-verify" | Never. Fix the hook failure on the branch. |
| "Checks came back empty — green by vacuous truth" | Name the zero-case: no CI (declared?), not fired yet (race), or wrong head. Only the first is green. |
| "The PR was closed, so it's finished" | Closed ≠ merged. Report why; the thread usually is not finished. |
