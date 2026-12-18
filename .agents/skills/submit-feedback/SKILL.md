---
name: submit-feedback
description: >-
  Use when a bug, defect, documentation error, or improvement idea must be captured. Route all findings to platform-paperclip (pc-task-*; or submit-feedback-chatwoot for sandboxed cross-repo ingress), search before filing, read back after posting, and record source project and origin (real-use or review). No issues or tasks on GitHub/Gitea.
---

# Submit feedback

An actionable finding must survive the session that found it. Capture it in
**`platform-paperclip`** (`pc-task-*`); never leave it only in chat, scratch, a
commit message, or a session handoff. **No issues or tasks are created on
GitHub or Gitea** — GitHub and Gitea are strictly Git code forges (PRs,
branches, CI checks, Releases).

> [!IMPORTANT]
> **Direct Paperclip vs. Sandboxed Chatwoot Ingress:**
> - **Default (`platform-paperclip`):** File and track all defects, TODOs, missing-tool escalations, and `C1` findings directly in `platform-paperclip` (`pc-task-*`) via `aiops_paperclip_submit` / `aiops_paperclip_queue_todo` (or `aiops-harness paperclip submit` / `queue-backlog`).
> - **Sandboxed / Cross-Repo Chatwoot Ingress:** Use **`submit-feedback-chatwoot`** (`aiops_desk_submit` / `aiops-harness desk submit`) when submitting through Support Desk, which sanitizes secrets and routes downstream tasks into `platform-paperclip`.

A finding also has to carry **where it came from**. A defect a real project hit
and a defect a review pass went looking for read identically once written up,
and the reader cannot recover the difference. Record it at capture time.

Requires access to `platform-paperclip` via MCP (`aiops_paperclip_*`) or CLI
(`aiops-harness paperclip ...`, with `--env dev|stage` and OpenBao `/dev/shm`
token or `OPENBAO_ENV_FILE`), or `submit-feedback-chatwoot` when Paperclip
credentials are intentionally absent in a sandbox.

## 1. Establish authority and destination

Read the active repository's `AGENTS.md` and any linked governance contract.
Determine:

- the owning repository (`repo_slug`, e.g. `aiops-harness` or `vladm3105/aiops-harness`);
- the `platform-paperclip` namespace (default `aidoc`), priority (`P0`–`P3`), severity, and autonomy tier (`green`/`yellow`/`red`);
- whether you have write credentials for `platform-paperclip` (or `aiops_desk_submit` for sandboxed Support Desk intake).

Filing into another repository's queue requires clear ownership evidence or
user authorization. Always route to `platform-paperclip` — do not create
GitHub/Gitea issues or local markdown `TODO.md` / `backlog.md` queues.

## 2. Promotion bar

Capture when any of these is true:

- another person or session could act on it;
- it reproduces at `file:line` and has a plausible fix shape;
- it is user-visible or blocks a consumer.

Do not file speculation, a problem already fixed by the current change, or a
duplicate. A local workaround does not remove the need to capture the owning
defect.

## 3. Classify the origin

Every finding carries one of two origin classes, decided by a single
falsifiable test — **name what broke, or it is a review finding**:

- **`real-use`** — a project hit this while doing its own work. Something
  broke, blocked, or shipped wrong, and you can name it: the run, the PR, the
  command, the consumer.
- **`review`** — a review, audit, scan, self-check, or reading pass went
  looking and found it. Nothing was blocked.

These rules keep the class honest:

- **The class is evidence, not a severity rating.** "It would break X" is
  `review`. A `review` finding can be critical, correct, and urgent and is
  still `review`. Do not promote one by arguing about its impact.
- **A repro you built to prove your own hypothesis is still `review`.** Every
  filed finding carries a reproduction, so "a command that failed" cannot be
  the test — it is true of both classes by construction. `real-use` requires
  the break to have happened in the project's own work, before and independent
  of the investigation that found it.
- **`real-use` outranks every `review` finding in the same queue.** It is
  never deferred behind one, and it is what a fresh session picks up first.
- **Name the source project, not the session.** The project that generated
  the finding is the one whose work surfaced it, which is often not the
  repository that owns the fix.

## 4. Search before filing

File against the repository slug that owns the fix (`repo_slug`), even when a
consumer project hit it.

Search existing `platform-paperclip` tasks and open/merged pull requests before
creating a new task:

```bash
uv run aiops-harness paperclip list --repo <repo-slug> --query 'distinctive terms' --json
gh pr list --repo OWNER/REPO --state all --search 'distinctive terms'
```

- Open matching Paperclip task (`pc-task-*`): append evidence via `aiops_paperclip_post_notice` / `aiops-harness paperclip post-notice`.
- Open matching `review` task you have now hit in real use: append the `real-use` evidence as a notice **and upgrade `origin=real-use`** via `aiops_paperclip_update` / `aiops-harness paperclip update <pc-task-id> --origin real-use --priority P1 --json`.
- Closed/resolved matching task (`Resolved`, `AutoMerged`, `Cancelled`) with a recurrence: submit a new regression Paperclip task and reference the prior `pc-task-*` ID in `source_ref` / description.
- Matching PR already fixes it: post a notice on the task (if one exists) linking the PR instead of creating a duplicate task.

## 5. Body contract

The Paperclip task description carries the full technical analysis:

```markdown
## Source
Origin: real-use | review
Project: <the repository or consumer that generated this>
Trigger: <the run, PR, command, or session where it surfaced>
What it blocked: <concrete impact, or "nothing — found by looking">

## Summary
One falsifiable statement of the defect and impact.

## Reproduction
Exact command, input, environment, and `file:line` evidence.

## Blast radius
What was inspected or executed, what is affected, and what is not.

## Why diagnosis was difficult
The misleading signal, silent failure, or interaction that hid the cause.

## Fix shape
A bounded implementation direction, including constraints.

## What is not broken
Nearby behavior verified as unaffected.
```

`Origin:` is the primary priority signal. Move existing analysis without
contracting it — do not replace evidence with a pointer to chat, scratch, a
local path, or an inaccessible artifact.

Redact before pasting. Tokens, keys, cookies, auth headers, and connection
strings never enter a draft literally — replace each with `<redacted>`
(keeping the shape, e.g. `Authorization: Bearer <redacted>`), then re-read
the full draft for secret shapes before publishing. When a finding's value
depends on exact bytes, name the shape instead of pasting them. This is the
`approval-gate` payload review applied to every publication.

## 6. Safe Paperclip publication

Prefer MCP tools (`aiops_paperclip_submit`, `aiops_paperclip_queue_todo`,
`aiops_paperclip_post_notice`, `aiops_paperclip_update`) or the `aiops-harness` CLI:

```bash
# New task in platform-paperclip (repo_slug owner/repo & alias_of normalized against registry/projects.yaml;
# unregistered repos fail closed outside --env dev):
uv run aiops-harness paperclip submit \
  "<concise defect title>" \
  --desc "$(cat draft.md)" \
  --repo <repo-slug> \
  --project-slug aiops \
  --sub-project <sub-project-slug> \
  --artifact-kind task \
  --namespace aidoc \
  --flow CODE2C \
  --priority P1 \
  --origin real-use \
  --severity high \
  --source-ref "<project>:<run-or-sha>" \
  --env stage \
  --json
```

Pass `--execution-model <model>` (or set `PAPERCLIP_EXECUTION_MODEL`, falling back to
`AIOPS_EXECUTION_MODEL` / `PAPERCLIP_GENERATOR_MODEL`; pass `--execution-model ""`
to opt out) on `paperclip submit` and `paperclip checkout` so `execution_model`
attribution is populated automatically. `execution_agent_uid` is strictly
server-verified from Steward `warrant_jws` claims — clients must never send or
spoof it.

For standalone post-completion `DIR2C` doc/canon/backlog follow-ups after a plan
epic is already `Resolved`, link the plan via `--source-ref <PLAN-NNN>` instead
of `--parent-task-id <closed-plan-task>`: parenting under a closed legacy task
with `plan_approved=False` triggers `HTTP 409 PLAN_CHECKOUT_GATE_BLOCKED` on
checkout (`client/api/routers/issues.py:1045-1058`) and `HTTP 422` if the legacy
plan predates `PLAN-069`'s `Result: ready` marker.

```bash
# Append follow-up evidence to an existing task (accepts pc-task-*, tk-<hex>, AIOPS-*, BLOCAL-*, or UUIDv7):
uv run aiops-harness paperclip post-notice <task-ref> \
  --type raw \
  -m "<concise evidence>" \
  --env stage \
  --json

# Upgrade origin / priority on an existing task:
uv run aiops-harness paperclip update <task-ref> \
  --origin real-use \
  --priority P1 \
  --env stage \
  --json
```

Read the write back before reporting success:

```bash
uv run aiops-harness paperclip get <task-ref> --env stage --json
```

An exit code alone is not proof that the intended payload persisted — verify
`task_id`, `short_id`, `human_alias`, `project_slug`, `sub_project`, `state`, `priority`, `origin`, and `description` in the `paperclip get` output.

To safely upgrade an existing task's `Origin:` inside its description (§4)
without wiping the body on a failed fetch, round-trip through a guarded temp
file:

```bash
BODY=$(mktemp)
trap 'rm -f "$BODY"' EXIT
uv run aiops-harness paperclip get <pc-task-id> --json \
  | jq -er '.description // ""' > "$BODY"
[ -s "$BODY" ] || { echo "fetch failed — refusing to update from an empty description" >&2; exit 1; }
# edit only the Origin: line inside the ## Source block in "$BODY", then:
uv run aiops-harness paperclip update <pc-task-id> --origin real-use --desc "$(cat "$BODY")" --json
uv run aiops-harness paperclip get <pc-task-id> --json | jq -r '.description' | head -6
rm -f "$BODY"
```

## 7. Report

Return the origin class (`real-use` or `review`), the source project, the
owning `repo_slug`, the destination (`platform-paperclip`), the `pc-task-*`
identifier, and the read-back result from `paperclip get`. If publication was
not authorized or credentials were missing, return a complete ready-to-submit
draft (`## Source` block included) and state which credential/endpoint is missing.
