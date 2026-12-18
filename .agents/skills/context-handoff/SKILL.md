---
name: context-handoff
description: >-
  Use when context is running out while the current task remains unfinished. Capture findings, record resumable state on the active work item, and confirm persistence without closing the task or performing a session wrap.
---

# Context handoff

Use this only when both conditions hold: the task is unfinished and context is
about to end. A finished thread uses `wrap-session`; an unfinished task with
enough context keeps going.

## 1. Read the repository declaration

Identify the active Paperclip (`platform-paperclip`, `pc-task-*`) task surface, handoff policy, remote persistence rules, and authorization for comments, commits, and pushes. Do not create or update issues or tasks on GitHub or Gitea.

## 2. Capture durable findings first

Route each actionable defect or improvement through `submit-feedback` (`platform-paperclip`, `aiops_paperclip_submit` / `aiops_paperclip_queue_todo`) or `submit-feedback-chatwoot` (`aiops-agent-support` / `aiops_desk_submit`) before writing resume state. A task-scoped note dies when the task finishes and is not a durable defect tracker.

## 3. Record resumable task state

Use the repository's declared in-progress Paperclip task (`pc-task-*`; if a Paperclip v0.5.0 task lease is active, record the `task_id` and `lease_epoch` or release the lock cleanly via `PaperclipLeaseGuard`). Prefer an execution notice (`aiops_paperclip_post_notice` / `aiops-harness paperclip post-notice <pc-task-id> --type raw`) on the active Paperclip task; otherwise use its declared WIP mechanism. Do not edit the session handoff unless the repository says it also owns mid-task state.

The resume record contains:

```markdown
## Resume state — YYYY-MM-DD, context boundary

- Done and verified: <work plus verification>
- Done, not verified: <remaining checks>
- In flight: <files and partial state>
- Documentation & SDD state: <touched docs/seed/, docs/sdd/, plans/, and pending docs-lint / docs-drift checks>
- Not started: <remaining scope>
- Next action: <one action requiring no rediscovery>
- Blockers: <reason and clearing condition>
- Assumptions: <each unverified claim>
```

When posting a Paperclip notice, pass sanitized content via `aiops_paperclip_post_notice` or `aiops-harness paperclip post-notice <pc-task-id> --type raw -m "..."` and read back with `aiops-harness paperclip get <pc-task-id> --json`. Writing to an external tracker requires repository or user authorization.

## 4. Preserve the work

If changes are uncommitted, state that plainly. Commit or push a WIP checkpoint
only when requested or authorized by repository policy. Never use `git add -A`
without first separating pre-existing changes from the current task.

When a push is authorized, verify the intended remote contains the checkpoint;
a local commit or successful command is not proof of persistence.

## 5. Report

Return the work-item identifier or local record path, read-back or persistence
evidence, remaining uncommitted state, and the exact next action. State that this
was a context handoff, not a wrap: the task remains open and nothing was closed.
