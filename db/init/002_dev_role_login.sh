#!/usr/bin/env bash
# Optional dev/local entrypoint helper (pc-task-2380 / T1.5).
# Grants LOGIN and sets password for non-superuser roles `engramory_app` and
# `engramory_worker` ONLY when the corresponding env vars are injected.
# Zero hardcoded passwords in SQL; uses psql :'var' quoting to avoid SQL injection.
set -euo pipefail

APP_ROLE="${ENGRAMORY_APP_DB_USER:-engramory_app}"
WORKER_ROLE="${ENGRAMORY_WORKER_DB_USER:-engramory_worker}"

if [ -n "${ENGRAMORY_APP_DB_PASSWORD:-}" ]; then
  psql -v ON_ERROR_STOP=1 \
    --username "$POSTGRES_USER" \
    --dbname "$POSTGRES_DB" \
    -v role_name="$APP_ROLE" \
    -v role_pw="$ENGRAMORY_APP_DB_PASSWORD" <<'EOSQL'
SELECT format('ALTER ROLE %I WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD %L', :'role_name', :'role_pw') \gexec
EOSQL
fi

if [ -n "${ENGRAMORY_WORKER_DB_PASSWORD:-}" ]; then
  psql -v ON_ERROR_STOP=1 \
    --username "$POSTGRES_USER" \
    --dbname "$POSTGRES_DB" \
    -v role_name="$WORKER_ROLE" \
    -v role_pw="$ENGRAMORY_WORKER_DB_PASSWORD" <<'EOSQL'
SELECT format('ALTER ROLE %I WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD %L', :'role_name', :'role_pw') \gexec
EOSQL
fi
