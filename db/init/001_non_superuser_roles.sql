-- Idempotent non-superuser role bootstrap for Engramory (T1.5 / pc-task-2380).
-- Ensures `engramory_app` (MCP/API plane) and `engramory_worker` (background sweep plane)
-- exist as NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS roles with least-privilege DML
-- grants and zero hardcoded passwords.
--
-- For LOGIN access in dev/stage, operators or OpenBao-backed provisioning MUST bind
-- passwords separately via ALTER ROLE ... WITH LOGIN PASSWORD '...' (never commit secrets).

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'engramory_app') THEN
        CREATE ROLE engramory_app NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
    ELSE
        ALTER ROLE engramory_app WITH NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'engramory_worker') THEN
        CREATE ROLE engramory_worker NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
    ELSE
        ALTER ROLE engramory_worker WITH NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
    END IF;

    GRANT USAGE ON SCHEMA public TO engramory_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO engramory_app;
    GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO engramory_app;
    ALTER DEFAULT PRIVILEGES IN SCHEMA public
        GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO engramory_app;
    ALTER DEFAULT PRIVILEGES IN SCHEMA public
        GRANT USAGE, SELECT ON SEQUENCES TO engramory_app;

    GRANT USAGE ON SCHEMA public TO engramory_worker;
    GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO engramory_worker;
    GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO engramory_worker;
    ALTER DEFAULT PRIVILEGES IN SCHEMA public
        GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO engramory_worker;
    ALTER DEFAULT PRIVILEGES IN SCHEMA public
        GRANT USAGE, SELECT ON SEQUENCES TO engramory_worker;
END $$;
