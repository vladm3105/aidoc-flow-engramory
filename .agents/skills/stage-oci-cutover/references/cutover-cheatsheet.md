# Stage Cutover Operational Cheatsheet

Reference snippets for [stage-oci-cutover](../SKILL.md) and [wrap-session](../../wrap-session/SKILL.md).

## 1. Stage Env Sourcing Order & Ephemeral `/dev/shm` `GIT_ASKPASS`

Always source `~/.profile`, `aiops-stage.conf`, and `/dev/shm/paperclip-stage-operator.env` **before** prepending `$AIOPS_HARNESS_ROOT/.venv/bin` to `PATH` (otherwise `~/.local/bin` can shadow `.venv/bin` and hide newer subcommands such as `docs closure-check`). When `~/.git-credentials` is empty while `GITEA_TOKEN` is loaded from `~/.profile`, use a temporary `0700` `/dev/shm` askpass helper scoped strictly to `gitea.int.aiops-flow.io` (fail-closed `exit 1` for all other hosts so `$GITEA_TOKEN` is never sent to GitHub or third-party remotes):

```sh
set -a
. ~/.profile 2>/dev/null || true
. ~/.config/environment.d/aiops-stage.conf
. /dev/shm/paperclip-stage-operator.env
set +a
export AIOPS_HARNESS_ROOT=<workspace-root>/aiops-harness
export AIDOC_FRAMEWORK_ROOT=<workspace-root>/aidoc-flow-framework
export PATH="$AIOPS_HARNESS_ROOT/.venv/bin:$PATH"

ASKPASS_FILE=$(umask 077 && mktemp /dev/shm/git-askpass-XXXXXX.sh)
trap 'rm -f "$ASKPASS_FILE"' EXIT
cat >"$ASKPASS_FILE" <<'EOF'
#!/usr/bin/env sh
case "$1" in
  "Username for 'https://gitea.int.aiops-flow.io':"*|"Username for 'https://gitea.int.aiops-flow.io/"*)
    printf '%s\n' "vladm3105"
    ;;
  "Password for 'https://gitea.int.aiops-flow.io':"*|"Password for 'https://gitea.int.aiops-flow.io/"*|"Password for 'https://vladm3105@gitea.int.aiops-flow.io':"*|"Password for 'https://vladm3105@gitea.int.aiops-flow.io/"*)
    printf '%s\n' "$GITEA_TOKEN"
    ;;
  *)
    exit 1
    ;;
esac
EOF
chmod 0700 "$ASKPASS_FILE"
export GIT_ASKPASS="$ASKPASS_FILE" GIT_TERMINAL_PROMPT=0
```

In **`aiops-harness` self-worktrees** (`<workspace-root>/aiops-harness-<slug>`), run `unset AIOPS_HARNESS_ROOT PAPERCLIP_BEARER_TOKEN PAPERCLIP_API_TOKEN` after sourcing, keep `OPENBAO_ENV_FILE=/dev/shm/paperclip-stage-operator.env`, and prepend `<worktree>/.venv/bin` to `PATH`.

## 2. Async `task autopromote -- staging` Merge Poll & `deploy-stage.yml` Watch

Fetch verify attestation notes with explicit refspec syntax (`git fetch gitea 'refs/notes/*:refs/notes/*'`, not `--notes=refs/notes/*`). Wait for the opened promotion PR to merge, capture `merge_commit_sha`, mirror, and watch `deploy-stage.yml` strictly on `head_sha == merge_commit_sha` (retrying only transient errors during `stage_inventory_stack` restarts):

```sh
git fetch gitea 'refs/notes/*:refs/notes/*'
task autopromote -- staging   # Opens PR #<N> and returns immediately

MERGE_SHA=$(python3 -c "
import http.client, json, os, time, urllib.error, urllib.request
tok = os.environ['GITEA_TOKEN']
for _ in range(90):
    try:
        req = urllib.request.Request(
            'https://gitea.int.aiops-flow.io/api/v1/repos/vladm3105/<repo>/pulls/<N>',
            headers={'Authorization': f'token {tok}'},
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            pr = json.loads(r.read().decode())
        if pr.get('merged'):
            print(pr['merge_commit_sha'])
            break
        if pr.get('state') == 'closed':
            raise SystemExit(f'PR closed without merge: {pr.get(\"number\")}')
    except urllib.error.HTTPError as e:
        if e.code not in (502, 503, 504):
            raise
    except (urllib.error.URLError, http.client.IncompleteRead, TimeoutError):
        pass
    time.sleep(10)
else:
    raise SystemExit('Timed out waiting for staging PR merge')
") || exit 1
[ -n "$MERGE_SHA" ] || exit 1
git fetch gitea staging && task mirror
```

Then poll `GET /api/v1/repos/vladm3105/platform-stage-ops/actions/runs?limit=20` inside the same transient-only exception filter (`HTTPError` `502`/`503`/`504`, `URLError`, `http.client.IncompleteRead`, `TimeoutError`) every `15s`, matching `run['head_sha'] == MERGE_SHA and 'deploy-stage.yml' in (run.get('path') or '')` until `status == 'completed'` and verifying `conclusion == 'success'`.

## 3. Disposable PG18 `FORCE RLS` Migration Test Patterns

When testing mirrored SQL migrations with `FORCE ROW LEVEL SECURITY` against a disposable PostgreSQL 18 container:

1. Grant schema `USAGE` before non-superuser read-only probes:
   ```sql
   CREATE ROLE stage_svc_paperclip LOGIN;
   CREATE ROLE stage_ro_superset LOGIN;
   CREATE SCHEMA IF NOT EXISTS paperclip AUTHORIZATION stage_svc_paperclip;
   GRANT USAGE ON SCHEMA paperclip TO stage_ro_superset;
   ```
2. Test wildcard fail-closed RLS by attempting to insert/select a **real tenant** (`'platform'`) while `app.current_tenant_id = '*'` (never `INSERT ... VALUES ('*', ...)`, which trivially satisfies `'*' = '*'`):
   ```sql
   SET ROLE stage_svc_paperclip;
   SELECT set_config('app.current_tenant_id', '*', false);
   INSERT INTO paperclip.<table> (tenant_id, ...) VALUES ('platform', ...); -- must fail closed (returncode != 0)
   ```
3. Verify catalog state (`relrowsecurity = true`, `relforcerowsecurity = true`, `pg_indexes` + `pg_index.indisvalid = true`) and cross-tenant `SELECT` returning `0` under unset `''`, `'*'`, and `'aidoc'`.

## 4. Exact `aiops-harness paperclip` CLI Flags & Deploy-Slot API

- `aiops-harness paperclip submit "<title>" --desc "<text>" --repo vladm3105/<repo> --tier green --env stage --json` (`--desc`, not a second positional argument)
- `aiops-harness paperclip checkout <id> --agent agent-aiops-dev --execution-model <model> --env stage` (`--agent`, not `--agent-id`)
- `aiops-harness paperclip post-notice <id> --type <poka_yoke_receipt|dev_notice|raw> --message "<text>" --env stage` (`--message`, not `--body`)
- `aiops-harness paperclip request-approval <id> --reason "<text>" ... --env stage --json` (`--reason` required)
- `aiops-harness paperclip distill <id> --env stage && git clean -fd -- .aidoc/engramory` (run only in a clean worktree where `.aidoc/engramory` was newly created by `distill`; leave pre-existing dirty `.aidoc/engramory` untouched)
- Stage deploy slot HTTP API (`X-Tenant-ID: platform`):
  - Claim / renew: `POST https://paperclip.int.aiops-flow.io/api/v1/locks/deploy-slot`
  - Release: `DELETE https://paperclip.int.aiops-flow.io/api/v1/locks/deploy-slot/deploy:stage?holder_agent_id=agent-aiops-dev`

## 5. Post-Human-Approval Gitea Rerun, Fix-Forward Unpause Dispatch & Deploy-Slot Swap

- **Preserve commit-bound human approvals:** After human approval in Paperclip UI (`EscalatedToHuman` -> `InGiteaCI`), do not amend or push a new commit. Keep `HEAD` unchanged, renew `deploy:stage`, re-trigger `verify.yml` (`POST .../actions/runs/<verify_run_id>/rerun`), and if `auto-merge.yml` does not merge within 5s after `verify.yml` turns green, re-trigger `POST .../actions/runs/<auto_merge_run_id>/rerun`.
- **Switch `deploy:stage` lock between tasks (`DELETE` -> `POST` to avoid `HTTP 409`):**
  ```sh
  curl -fsS -X DELETE -H "Authorization: Bearer $PAPERCLIP_BEARER_TOKEN" -H "X-Tenant-ID: platform" \
    "https://paperclip.int.aiops-flow.io/api/v1/locks/deploy-slot/deploy:stage?holder_agent_id=agent-aiops-dev"
  curl -fsS -X POST -H "Authorization: Bearer $PAPERCLIP_BEARER_TOKEN" -H "X-Tenant-ID: platform" \
    -H "Content-Type: application/json" \
    -d '{"slot_name":"deploy:stage","holder_agent_id":"agent-aiops-dev","task_id":"pc-task-NNN","plat_id":"PLAT-NNN","ttl_seconds":3600}' \
    "https://paperclip.int.aiops-flow.io/api/v1/locks/deploy-slot"
  ```
- **Audited fix-forward unpause dispatch after `staging` merge:**
  ```sh
  curl -fsS -X POST -H "Authorization: token $GITEA_TOKEN" -H "Content-Type: application/json" \
    -d '{"ref":"staging","inputs":{"action":"deploy","unpause":"true","plat_id":"PLAT-NNN"}}' \
    "https://gitea.int.aiops-flow.io/api/v1/repos/vladm3105/platform-stage-ops/actions/workflows/deploy-stage.yml/dispatches"
  ```
  Match the new run by `id > prev_max_id`, `event == "workflow_dispatch"`, `head_sha == MERGE_SHA`, and `"deploy-stage.yml"` in `path`, confirm `STAGE_DEPLOY_PAUSED` returns `HTTP 404`, then close the superseded `[auto-revert]` PR and `Cancelled` its Paperclip task.

## 6. OCI `StorageLimitExceeded` Metering Lag & Loopback vs. Traefik ForwardAuth Canaries

- **OCI Object Storage `StorageLimitExceeded` on OpenTofu state lock:** Never bypass cloud backups or weaken OpenTofu remote state locking when `PutObject` to `platform-tofu-state-staging` returns `HTTP 400 StorageLimitExceeded` after pruning objects. OCI tenancy storage metering sweeps asynchronously (~20–40 min). Wait for metering to reconcile (polling read-only OCI namespace usage or scheduling a check), keep transient `[auto-revert]` PRs unmerged while waiting, re-dispatch `deploy-stage.yml` once quota clears, and close superseded `[auto-revert]` PRs (deleting their branches) and resolve/cancel their Paperclip incident tasks after `deploy-stage.yml` succeeds.
- **Loopback vs. External HTTPS `/ui/api/*` Canary Probes:** External `https://paperclip.int.aiops-flow.io/ui/api/*` sits behind Traefik Authentik ForwardAuth (`HTTP 302` on bearer requests without an SSO cookie), while `/api/v1/*` reaches FastAPI directly (`HTTP 403` on unauthorized bearer). Run mutating/direct `/ui/api/*` verification canaries (such as `verify-plan012-stage-canary.py --verify-plan015-e2e --apply`) against Stage loopback (`http://127.0.0.1:13100`), and treat external HTTPS `HTTP 302` on `/ui/api/*` as expected edge auth enforcement.

## 7. Spoke `build-stage-image.yml` Vuln-Gate, `INV-PC-09` Follow-Ups, & Runner Toolchain Patterns

- **`python:3.12-slim` OSV + Trivy baseline remediation:** To clear both `PyPI/pip` (`PYSEC-2026-196`) and Debian 13 base OS (`apt`/`openssl`) fixed HIGH CVEs cleanly without waivers, upgrade OS packages and strip base `pip`/`ensurepip` inside the image build step:
  ```dockerfile
  RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends \
      && apt-get install -y --no-install-recommends \
      <runtime-apt-packages> \
      && rm -rf /var/lib/apt/lists/* \
      && python -m pip uninstall -y pip \
      && rm -rf /usr/local/lib/python3.12/ensurepip
  ```
- **Third-party monolithic vendor images (`apache/superset`, `kestra`, `activepieces`):** Because `build-stage-image.yml@refs/heads/dev` skips builds when `runtime-filter` sees only CI/workflow edits (`build_needed=false`), upstream vendor base-image CVEs often appear for the first time on `refs/tags/v*-rc.*`. When upstream fixes are bundled inside the vendor base image, configure governed time-boxed `vuln_gate_mode: "advisory"`, `vuln_gate_advisory_reason`, and `vuln_gate_advisory_expires` (`<= 90d`) in `.aidoc/stage-images.json` linked to a tracked `yellow` follow-up Paperclip task.
  - **`INV-PC-09` child-tier rule on follow-ups:** Paperclip rejects creating a `yellow` follow-up task with a `red`-escalated task as `--parent-task-id`. Attach the `yellow` remediation follow-up to the `yellow` umbrella task (or omit `--parent-task-id`) and link `--source-ref <red_task_id>`.
- **Rust `cargo-audit` CVSS 4.0 & read-only runner `mise` mount:** Pin `"cargo:cargo-audit" = "0.23.0"` (MSRV `1.88`) in `mise.toml` so RustSec CVSS v4.0 advisories parse cleanly, mirror documented unaffected `osv-scanner.toml` waivers (`<= 60d`) in `.cargo/audit.toml`, and when `aidoc-gitea-ci-runner:local` mounts `/opt/aidoc/mise/installs` read-only (`rust` not prebaked), mirror existing entries into a writable `MISE_DATA_DIR` / `MISE_CACHE_DIR` overlay in `.gitea/workflows/verify.yml` before `jdx/mise-action`.
