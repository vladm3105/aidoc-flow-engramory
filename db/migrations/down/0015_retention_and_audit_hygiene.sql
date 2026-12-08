-- Rollback for 0015 — Retention Indexes & Supersession FK Hygiene.

BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE public.memories
    DROP CONSTRAINT IF EXISTS fk_memories_supersedes;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_class rel ON rel.oid = c.conrelid
        JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
        WHERE nsp.nspname = 'public'
          AND rel.relname = 'memories'
          AND c.conname = 'memories_supersedes_fkey'
    ) THEN
        ALTER TABLE public.memories
            ADD CONSTRAINT memories_supersedes_fkey
            FOREIGN KEY (supersedes)
            REFERENCES public.memories(id);
    END IF;
END $$;

DROP INDEX IF EXISTS idx_memory_retrievals_tenant_retrieved_at;
DROP INDEX IF EXISTS idx_memories_tenant_superseded_valid_to;

COMMIT;
