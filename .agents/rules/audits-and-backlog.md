---
paths:
  - "**/docs/audits/**"
  - "**/AUDIT-*.md"
  - "**/docs/sdd/09_CHG/**"
  - "**/docs/sdd/08_IPLAN/**"
---

# Audit Ledger & Centralized Paperclip Backlog Governance

## 1. Canonical Placement & Naming

- Repository audit reports MUST live under `docs/audits/AUDIT-YYYY-MM-DD_<slug>.md` (never at repository root or inside `docs/` top-level runbooks).
- Every audit file MUST include complete 9-key YAML frontmatter (`DOC-FM-000`) with `kind: audit`, `status: active`, and valid `watched_paths`.
- Downstream documentation walkers (`docs smoke-run`, `docs check-drift`, `docs export-llms`, `docs slice-runbook`, `docs build-portal`, `extract_docs_graph`, `EngramoryClient.knowledge_search`) exclude `docs/audits/` (`kind: audit`), whereas `docs lint --strict` continues to enforce `DOC-CHUNK-001` (`<= 450` words per H2/H3/H4 subsection) and secret hygiene (`DOC-SEC-001`).

## 2. Mandatory `## Disposition ledger` & `[I-09]` Waiver Independence

- Every audit report MUST contain exactly one `## Disposition ledger` section. Split large audits across `#### Wave ...` subsections so every chunk stays `<= 450` words.
- Every ledger table MUST declare columns: `Finding ID | Severity | Disposition | Target / Ticket | Rationale`.
- No row across any severity (`BLOCKER`, `CRITICAL`, `HIGH`, `MEDIUM`, `LOW`) may have empty or `UNMAPPED` / `TBD` / `TODO` values in `Disposition` or `Target / Ticket`.
- Allowed dispositions: `paperclip`, `fixed`, `waived`, `duplicate`, `out-of-scope`, `deferred`, `superseded`, `tracked`.
  - **`paperclip`:** `Target / Ticket` MUST reference a real `pc-task-<id>` ticket ID (validated via `aiops-harness audit-check [--verify-paperclip]`). Do NOT fabricate fake `pc-task-*` IDs when Paperclip is degraded or offline.
  - **`tracked`:** `Target / Ticket` MUST reference a canonical artifact (`CHG-NN`, `IPLAN-NN`, `PLAN-NNN`, `GH-N`, `#N`, or `commit:<sha>`).
  - **`waived` (`[I-09]` Evaluator Independence):** `Target / Ticket` MUST match `waiver:<human-id>` (non-agent human principal different from the audit author) AND `Rationale` MUST be `>= 15` characters.

## 3. Centralized Backlog & CHG + IPLAN Execution Flywheel

- **Centralized Sole Tracker (`platform-paperclip`):** `platform-paperclip` (`pc-task-*` / `tk-<hex>` / `AIOPS-*` / `BLOCAL-*`) is the sole engineering issue and task tracker and centralized backlog for bugs, discovered `TODO` / follow-up items, missing tools, `C1` work, and audit findings (via `aiops_paperclip_queue_todo`, `aiops_paperclip_submit`, or `aiops-harness paperclip queue-backlog`), linked to parent CHG tasks, Virtual Project scope (`project_slug`, `sub_project`, `affected_sub_projects` per `registry/projects.yaml`), and `execution_model` attribution. Paperclip accepts all 5 task reference forms (`pc-task-*`, `tk-<hex>`, `AIOPS-*`/`BLOCAL-*`, UUIDv7, unambiguous `>=6-hex` prefix). No issues or tasks are created on GitHub or Gitea — GitHub and Gitea are strictly Git code forges (PRs, branches, CI checks, Releases).
- **Paperclip-First Execution Gate:** `platform-paperclip` (`--env stage`, `https://paperclip.int.aiops-flow.io`) is the **Paperclip Engineering Control Plane** (centralized internal tasks and agents activity manager/tracker). No execution tasks without Paperclip tasks: before starting any non-trivial implementation, remediation, or backlog task (anything beyond read-only inspection), search (`paperclip list --env stage [--project-slug <slug>] [--sub-project <repo>]`), submit newly identified work (`paperclip submit --env stage`), read it back (`paperclip get`), and take custody (`paperclip checkout` / `InProgress` notice) **before** allocating worktrees or editing code. Every Paperclip task MUST reflect proper and actual status during and after execution (`Resolved`/`AutoMerged`/`Blocked`/`Cancelled`) with execution notices and `paperclip get` read-back verification.
- **CHG + IPLAN Execution Ledger:** `docs/sdd/09_CHG/` + `docs/sdd/08_IPLAN/` + `docs/sdd/graph/` remain the Git source of truth. Ingest active work into Paperclip via `aiops_chg_sync_paperclip` (`aiops-harness chg ingest-paperclip`), record execution milestones via `aiops_paperclip_post_notice`, and distill completed resolutions into Engramory via `aiops_task_distill_engramory` (`aiops-harness paperclip distill`).
