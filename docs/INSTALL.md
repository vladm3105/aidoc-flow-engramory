---
id: doc-engramory-install
title: "Installing Engramory (dev tier)"
kind: runbook
domain: aidoc-flow-engramory
namespace: ns:platform
status: active
autonomy_tier: green
watched_paths:
  - "docker-compose.yml"
  - "db/init/001_non_superuser_roles.sql"
  - "db/init/002_dev_role_login.sh"
last_verified: 2026-12-27
---

# Installing Engramory (dev tier)

> **Scope:** single-tenant dev/pre-prod host (ADR-10 dev tier). Production
> deployment (MCP gateway + OIDC) is a later cycle. Contract for the CLI used
> below: `sdd/06_SPEC/SPEC-07_cli_face.yaml`.

## Prerequisites

- Python ≥ 3.12
- Docker + Docker Compose
- Ports: the store publishes on `5432` by default. **If 5432 is taken on your
  host** (common when another Postgres runs locally), set an override before
  `make up` — e.g. in `.env` at the repo root:

  ```bash
  POSTGRES_HOST_PORT=55432
  ```

  The Makefile loads `.env` automatically; compose then publishes
  `55432 -> 5432`.

## 1. Stand up the store

```bash
git clone https://github.com/vladm3105/platform-engramory.git
cd platform-engramory
make up        # pgvector/pg16 + the rest of the dev stack
make migrate   # applies db/migrations/*.sql in order
```

Credentials default to `engramory` / `change_me` / db `engramory`
(override via `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` in `.env`).
Admin/superuser credentials are reserved strictly for schema initialization and
migrations; runtime `mcp` and `worker` services connect with non-superuser
`engramory_app` / `engramory_worker` roles (`NOSUPERUSER`, `NOBYPASSRLS`)
bootstrapped by `db/init/001_non_superuser_roles.sql` and migration `0011`.
In local dev, `db/init/002_dev_role_login.sh` automatically grants `LOGIN` and
sets passwords from `ENGRAMORY_APP_DB_PASSWORD` / `ENGRAMORY_WORKER_DB_PASSWORD`.
On Stage, provision `LOGIN` passwords via OpenBao-backed operator provisioning:

```sql
ALTER ROLE engramory_app WITH LOGIN PASSWORD '<from-openbao>';
ALTER ROLE engramory_worker WITH LOGIN PASSWORD '<from-openbao>';
```

## 2. Install the CLI

```bash
pip install -e .
# Optional: deep layout/table extraction via Docling (not bundled in the slim runtime image)
# pip install -e '.[extraction]'   # or: uv sync --extra extraction
engramory --help
```

Without `--extra extraction`, `SmartExtractionRouter` falls back automatically to
native Markdown/text/PDF/HTML extractors so the default Docker runtime stays minimal.

`python -m engramory` is an exact alias when the entry point is not on PATH.

## 3. Initialize your agent identity

```bash
engramory init \
  --agent-id my-agent \
  --project-id my-project \
  --tenant-id default \
  --dsn "postgresql://engramory:change_me@localhost:${POSTGRES_HOST_PORT:-5432}/engramory"
```

This scaffolds `.engramory/config.toml` (gitignored — it carries the DSN),
registers the agent's L3 profile, and is idempotent. The identity in this
file is client-supplied and therefore trusted **only** in the dev tier:
the CLI refuses to run when `ENGRAMORY_PROFILE` is anything but `dev`
(exit 2, per ADR-10).

## 4. Smoke check

```bash
engramory --json status
# {"store": "ok", "episodes": 0, "kb_sections": 0}
```

First full round-trip (see `AGENT-QUICKSTART.md` for the agent workflow):

```bash
engramory memory add --content "first remembered fact"
engramory memory distill        # interim reflect: episodes -> retrievable memories
engramory --json memory search --query "fact"
```

## Exit codes (normative, SPEC-07)

| Code | Meaning |
|---|---|
| `0` | success |
| `1` | fail-closed reject — authz deny, invalid input, unknown id |
| `2` | usage / config / environment (including the dev-tier fence) |
| `3` | retryable — the store is unreachable; re-run later |

## Uninstall / reset

```bash
make down                # stop the stack (data volumes persist)
docker compose down -v   # stop AND delete data volumes
pip uninstall engramory
rm -rf .engramory
```
