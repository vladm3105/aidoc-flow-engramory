---
name: sdd-gates
description: >-
  Run the CHG gate battery (GATE-01 through GATE-CODE) for the touched layers, dispose every finding via the error catalog, and never merge while red.
---

# SDD Gate Runner

> Framework skill — routes to `.aidoc/framework/framework/layers/09_CHG/gates/` (GATE-01,
> GATE-03, GATE-06, GATE-08, GATE-CODE, GATE-SPEC), `GATE_ERROR_CATALOG.md`,
> and `GATE_INTERACTION_DIAGRAM.md`.
> Paths below use `<skills-root>` = `.agents/skills/` (framework root: `.aidoc/framework/framework/`).

## 1. Select gates by touch

Run the gates for the layers the change touches, not the whole battery by
default: GATE-01 for business/product surface, GATE-03 for requirements and
architecture, GATE-06 for design and test, GATE-08 for the IPLAN itself,
GATE-CODE for any code or implementation artifact, GATE-SPEC for normative
`framework/` edits. A skill-only change still runs the structural and
conformance gates on its PR — "docs-only" is a scope statement, not a
verification waiver.

## 2. Dispose every finding

Every finding resolves through `GATE_ERROR_CATALOG.md`: fix the cause in
the worktree and re-run to green. Additive findings (index rows, registry
entries, pins) resolve directly; semantic findings (logic, policy,
contradicted contracts) mean stop and escalate — never route around a red
gate with a skip flag or an admin override.

## 3. Merge only on green

When a required check fails, fix every error from the failed logs, push,
and re-watch from the new head — a previous run's green is not this
commit's. Stop and report to the human when the same check fails twice
after a fix attempt, or when the fix reaches beyond the PR's scope.

## 4. Paperclip Approval Gate & Metadata Synchronization

Before invoking `task autoship` on repositories enforced by `verify / paperclip-judge`, keep the active `pc-task-*` synchronized on Stage Paperclip (`--env stage`):

- Bind plan/reviewer metadata via `aiops-harness paperclip update <task_id> --plan-ref <repo:path> --yellow-review-tier <tm|po_pm|cto|cto_popm> --generator-model <concrete-model> --env stage`.
- For `yellow`-tier evaluations, use `aiops-harness paperclip review-evaluate` (invokes `/api/v1/issues/{id}/review-evaluate` and falls back to `/judge-evaluate` only on HTTP `404`/`405`).
- Ship approval verification (`aiops-harness paperclip check-approval`, `.ci/bin/lib.sh`, `.ci/bin/ship`) accepts both `llm_reviewer` and legacy `llm_judge` as valid `yellow`-tier automated `approver_type` values; `red`-tier gates, trust-root self-edits, and `ALLOW_TEST_DELETION=1` strictly require `approver_type == "human"`.
