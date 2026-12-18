---
name: issue-triage
description: >-
  Triage platform-paperclip tasks (pc-task-*) on a working repo — validate claims live against the tree, assess priority, update Paperclip metadata, and post a triage notice; or pre-validate a task before implementation. No GitHub/Gitea issues. Set REPO and BASE before use.
---

# Paperclip Task Triage

Triage = assess + update metadata (`priority`/`severity`/`origin`) + post notice. Triage NEVER implements, cancels, resolves, or rewrites history.

Two modes share one verification core (§§0–2). Mode A (§§3–4) answers "what is this task worth" — priority, metadata, next step. Mode B (§4B) answers "may I implement now" — go/no-go. The mode is recorded in the notice header; a Mode B notice is never a duplicate of a Mode A notice.

**Complete Paperclip Standard:** All engineering issues and tasks live in **`platform-paperclip` (`pc-task-*`)**. **No issues or tasks are created, queried, or triaged on GitHub or Gitea.**

## 0. Preconditions

- Access to `platform-paperclip` via MCP (`aiops_paperclip_*`) or CLI (`uv run aiops-harness paperclip get|list|update|post-notice`, with `--env dev|stage` and OpenBao `/dev/shm` token / `OPENBAO_ENV_FILE`); local clone on `$BASE`, clean tree.
- `gh` is used ONLY for PR / GitHub Actions CI checks (`gh pr checks`, `gh run view`), never for issues.
- Set `REPO` (`OWNER/NAME` or `<repo_slug>`) and `BASE` (the integration branch, e.g. `dev`) before use.
- Read the repo's project appendix (§5) and Engramory session memory (`recall`) first; they override anything stale below. If absent (fresh machine), proceed without them.

## 1. Fetch the Paperclip task live

```sh
uv run aiops-harness paperclip get <pc-task-ref> --json
```

`<pc-task-ref>` accepts all 5 Paperclip reference forms (`pc-task-*`, `tk-<hex>`, `AIOPS-*`/`BLOCAL-*`, UUIDv7, unambiguous `>=6-hex` prefix). Record: `state`, `priority`, `origin`, `severity`, `repo_slug`, `project_slug`, `sub_project`, `affected_sub_projects`, `execution_model`, `parent_task_id`, `depends_on`, description, and existing notices/comments (`comments` / execution notices), plus every factual claim (file paths, line numbers, counts, error text). Filed line numbers rot fast — treat them as hints, never facts.

If the task state is already terminal (`Resolved`, `AutoMerged`, `Cancelled`), stop and report that with evidence — never triage a corpse, never re-triage a closed task.

### Review the full notice/comment thread

The task description is only the opening claim — read every notice/comment, oldest first:

- Attribute each follow-up claim (correction, reproduction, "+1", proposed fix) to its author and timestamp; verify load-bearing ones under §2 exactly like description claims.
- Corrections inside the thread supersede the opening description — triage the corrected claim, and name what it supersedes in the notice.
- A prior triage notice changes the job: post a delta per §4, never a duplicate full notice. If an earlier verdict's evidence rotted (file moved, rule renumbered, version advanced), say so with the fresh check.
- Stale or resolved sub-threads get one line in the notice, never an in-thread argument with the commenter.

## 2. Verify each claim against the tree (the core discipline)

For every claim, run the check; never trust the task text:

- Fresh upstream base first: run `git fetch gitea dev` and inspect `gitea/dev` (`git grep ... gitea/dev`, `git show gitea/dev:<path>`) rather than trusting a potentially stale local `HEAD`/`dev` checkout.
- File/line exists? `grep -n`, `sed -n`, `git log --oneline -3 -- <file>`
- "X never held / never ran"? Full-history enumeration (`git log`, `git show <sha>:<file>`) or CI run logs
- Counts? Reproduce the measurement; note when your recount corrects the filing
- CI behavior? `gh pr checks <n>` / `gh run view --log-failed` (or Gitea Actions status on PRs)
- Stage / epic-closure claims ("already implemented"): verify both live Stage endpoints/status and that planned runtime config blocks (e.g., `litellm_config.yaml`, compose, routes) are actually uncommented/activated on `gitea/dev`, not merely merged as dormant scaffolding.

Mode B adds one more: `git log` on every cited file since the task's `created_at` date — claims rot, and the filing-date diff is the rot detector.

## 3. Assess (Mode A)

**Priority** by blast radius, never by adjectives in the task text. The repo appendix owns the exact rubric; the default shape is `P0` (CI red / security / data loss — say so prominently in the notice and ask whether to fix now; triage alone underserves it), `P1` (contract falsehoods that misroute agents or consumers), `P2` (real gaps with workarounds), `P3` (stale prose, nits).

**Metadata & Origin:** Inspect related tasks first (`uv run aiops-harness paperclip list --repo <repo_slug> [--project-slug <project_slug>] [--sub-project <repo_slug>] --json`). Update `priority`, `severity`, and `origin` (`real-use` vs `review`, where `real-use` outranks `review`) and verify `project_slug`/`sub_project`/`affected_sub_projects` directly on the Paperclip task instead of leaving suggestions unapplied.

**Cluster:** Link related `pc-task-*` IDs (`depends_on` or explicit reference in the notice) with the order to read or fix them in.

**Ownership — route to the owning repo when another repo owns it:** the test is ownership, not severity. If the defect lives in another repo (a sibling, a submodule, an upstream canon), the task belongs to that repo's `repo_slug`. Record the ownership verdict in the triage notice; execution per §7.

## 4. Post the triage notice + update metadata (Mode A)

Owner-voice: factual, concise, no chitchat, no raw tool dumps — evidence, not transcripts. Publish cleanly via `aiops_paperclip_post_notice` / `aiops-harness paperclip post-notice` and update fields via `aiops_paperclip_update` / `aiops-harness paperclip update`, then read back with `paperclip get` — exit code alone never proves persistence.

If a triage notice already exists, post a delta (`## Re-triage notice (YYYY-MM-DD)` — what changed, per-claim verdict), never a duplicate full notice. Otherwise post one notice in this shape:

```md
## Triage notice (YYYY-MM-DD)
- Priority: P1 · Origin: real-use|review · Severity: <high|medium|low> · Area: <area>
- Assessment: <what's actually wrong, with verification evidence>
- Cluster: <related pc-task-* IDs + order>
- Next step: <smallest safe fix direction, incl. what NOT to touch>
```

Example CLI commands + mandatory read-back (always use single quotes `-m '...'` or a single-quoted heredoc `<<'EOF'` so bash never expands markdown backticks as command substitutions):

```sh
uv run aiops-harness paperclip update <pc-task-ref> --priority P1 --severity high --json
uv run aiops-harness paperclip post-notice <pc-task-ref> --type raw -m '...' --json
uv run aiops-harness paperclip get <pc-task-ref> --json
```

Do not resolve, cancel, or implement during triage.

## 4B. Mode B — pre-implementation validation

Run the shared §§0–2 core verbatim first, then branch here instead of §§3–4. Mode B NEVER implements either: it authorizes a vehicle (§5 appendix names the repo's), it does not write the fix.

- **Per-claim verdicts.** Every description + notice claim gets one: `ALIVE` (still reproduces on current `$BASE` — cite the fresh check), `DEAD` (contradicted by the tree — cite the evidence), or `PARTIAL` (name exactly what survives).
- **Supersede scan.** Search the repo's later change records, decisions, merged PRs, and open branches/attempts for anything that already fixed, scoped, or declined the claim. Name links or record "none found" — never assume.
- **Implementation vehicle.** Classify per the repo's change procedure and re-check blast radius against the current tree (the filing-time radius may have shifted).
- **Terminal verdict.** Exactly one: `GO` (all load-bearing claims `ALIVE`, no superseder), `SCOPED-GO` (a `PARTIAL` subset survives — name the surviving scope; the rest is not authorized), `STALE` (claims no longer reproduce, no superseder), `SUPERSEDED` (link the superseder), or `ALREADY-FIXED` (cite the merged evidence). On `STALE` / `SUPERSEDED` / `ALREADY-FIXED`, report with evidence and stop — do not open a vehicle around the verdict.
- **Notice shape:**

```md
## Pre-implementation verdict (YYYY-MM-DD, <base> @ <sha>)
- Verdict: GO | SCOPED-GO | STALE | SUPERSEDED | ALREADY-FIXED
- Claims: <id>: ALIVE | DEAD | PARTIAL — <evidence>
- Supersede scan: <links or "none found">
- Vehicle: <repo procedure classification> · Blast radius re-check: <result>
```

- **Memory.** §6 applies with one addition: record Mode B verdicts with the `$BASE` SHA they were verified against, so a later session can tell the verdict rotted instead of re-reading or re-trusting it.
- **Independence.** When the verdict is `GO` on a high-stakes task or a contested claim, prefer a fresh-context second opinion (`judge != implementer`) before opening the vehicle. Low-stakes `GO` verdicts do not owe one.

## 5. Project appendix (per repo — never hardcoded globally)

Each repo fills in: priority rubric, known defect classes (each with Why and How-to-apply), standing rules (PR trailer `Closes: pc-task-<id>`, commit phrases, pre-push suites, required-checks invariant), memory paths, and the change procedure §4B classifies vehicles against. The appendix lives with the repo (an `issue-triage-local` skill or repo docs this skill points at) — never in this file.

## 6. Write back to memory

Triage results must outlive the session: record ordering decisions (what goes first and why), any new defect class with its Why/How-to-apply, and corrected counts in Engramory. The next session starts from memory and Paperclip, not from re-reading raw chat.

## 7. Route ownership to another repo

Only after §§1–4 are done on the local task — the triage notice carrying the ownership verdict posts here first, so the trail survives the move.

1. Cite the ownership evidence in the notice (which repo owns the file/workflow, with `file:line` or workflow path).
2. Run the `approval-gate` check if crossing into another repository's backlog; never self-approve protected cross-repo changes.
3. Update `repo_slug` via `aiops-harness paperclip update <pc-task-id> --repo <owning-repo-slug> --json` (or, where repo policy requires a fresh task in the target repo, submit a linked Paperclip task with `source_ref: <source-pc-task-id>` and cancel the local duplicate referencing the target `pc-task-*`).
4. Read the task back with `aiops-harness paperclip get <pc-task-id> --json` to confirm ownership landed.
5. Record the move in memory (§6) with the reason. Never re-triage a cancelled duplicate.

## What this skill is not

Capture belongs to `submit-feedback` (`platform-paperclip`) or `submit-feedback-chatwoot` (`aiops-agent-support` / `aiops_desk_submit`, which correlates intake tickets via deterministic `UUIDv5 request_id`), continuity to `wrap-session` / `context-handoff`, SDD pre-implementation flow classification to `sdd-chg-triage` and `sdd-chg-flow`, and pre-work re-validation mandates to `AGENTS.md`. Triage sits between capture and implementation; it replaces none of them.
