-- 0015 — FK-Safe Retention Indexes & Supersession FK Hygiene (PLAN-027 Phase 4 / CHG-017: pc-task-1454).
-- Idempotent across re-runs.

BEGIN;
SET LOCAL lock_timeout = '5s';

-- 1. Support fast bounded retention sweeps on superseded memories and unrated retrievals.
CREATE INDEX IF NOT EXISTS idx_memories_tenant_superseded_valid_to
    ON public.memories (tenant_id, valid_to)
    WHERE status = 'superseded';

CREATE INDEX IF NOT EXISTS idx_memory_retrievals_tenant_retrieved_at
    ON public.memory_retrievals (tenant_id, retrieved_at);

-- 2. Replace restrictive NO ACTION self-referential FK on memories(supersedes)
--    with ON DELETE SET NULL so superseded chains prune cleanly in bounded batches.
DO $$
DECLARE
    con_name text;
BEGIN
    SELECT c.conname
    INTO con_name
    FROM pg_constraint c
    JOIN pg_class rel ON rel.oid = c.conrelid
    JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
    JOIN pg_attribute att ON att.attrelid = rel.oid AND att.attnum = ANY(c.conkey)
    WHERE nsp.nspname = 'public'
      AND rel.relname = 'memories'
      AND c.contype = 'f'
      AND att.attname = 'supersedes'
    LIMIT 1;

    IF con_name IS NOT NULL AND con_name <> 'fk_memories_supersedes' THEN
        EXECUTE format('ALTER TABLE public.memories DROP CONSTRAINT %I', con_name);
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint c
        JOIN pg_class rel ON rel.oid = c.conrelid
        JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
        WHERE nsp.nspname = 'public'
          AND rel.relname = 'memories'
          AND c.conname = 'fk_memories_supersedes'
    ) THEN
        ALTER TABLE public.memories
            ADD CONSTRAINT fk_memories_supersedes
            FOREIGN KEY (supersedes)
            REFERENCES public.memories(id)
            ON DELETE SET NULL;
    END IF;
END $$;

COMMIT;
