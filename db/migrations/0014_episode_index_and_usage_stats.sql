-- 0014 — Episode Provenance Indexes, Variant Uniqueness, Memory Usage Stats & Distillation Leases
-- (PLAN-027 / CHG-014: pc-task-1451).
-- Idempotent across re-runs.
-- Migrator role note: FORCE ROW LEVEL SECURITY is enabled on canonical tables (0011/0012);
-- running this migration on non-empty tables requires a SUPERUSER or BYPASSRLS role.

BEGIN;
SET LOCAL lock_timeout = '5s';

-- 1. Fast episode_id provenance lookup index per (tenant_id, agent_id).
CREATE INDEX IF NOT EXISTS idx_memories_tenant_agent_episode_id
    ON memories (tenant_id, agent_id, (provenance->>'episode_id'))
    WHERE provenance ? 'episode_id';

-- 2. Soft-retire any pre-existing live duplicate (episode_id, brain_variant) rows
--    before creating the live unique partial index (keeps highest confidence, newest valid_from).
WITH ranked_live_dups AS (
    SELECT id,
           FIRST_VALUE(id) OVER (
               PARTITION BY tenant_id, agent_id, (provenance->>'episode_id'), COALESCE(provenance->>'brain_variant', 'default')
               ORDER BY confidence DESC NULLS LAST, valid_from DESC NULLS LAST, id DESC
           ) AS winner_id,
           ROW_NUMBER() OVER (
               PARTITION BY tenant_id, agent_id, (provenance->>'episode_id'), COALESCE(provenance->>'brain_variant', 'default')
               ORDER BY confidence DESC NULLS LAST, valid_from DESC NULLS LAST, id DESC
           ) AS rn
    FROM memories
    WHERE provenance ? 'episode_id'
      AND valid_to IS NULL
)
UPDATE memories m
SET valid_to = now(),
    status = 'superseded',
    provenance = jsonb_set(
        COALESCE(m.provenance, '{}'::jsonb),
        '{superseded_by_winner}',
        to_jsonb(r.winner_id::text),
        true
    )
FROM ranked_live_dups r
WHERE m.id = r.id
  AND r.rn > 1;

CREATE UNIQUE INDEX IF NOT EXISTS uq_memories_episode_variant
    ON memories (tenant_id, agent_id, (provenance->>'episode_id'), COALESCE(provenance->>'brain_variant', 'default'))
    WHERE provenance ? 'episode_id' AND valid_to IS NULL;

-- 3. Retrieval telemetry summary table (decouples read-path retrieval counts from memories rows).
CREATE TABLE IF NOT EXISTS public.memory_usage_stats (
    tenant_id TEXT NOT NULL,
    memory_id UUID NOT NULL REFERENCES public.memories(id) ON DELETE CASCADE,
    retrieval_count INTEGER NOT NULL DEFAULT 0,
    last_retrieved_at TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, memory_id)
);

-- Backfill from canonical memories + memory_retrievals BEFORE enabling FORCE ROW LEVEL SECURITY.
INSERT INTO public.memory_usage_stats (tenant_id, memory_id, retrieval_count, last_retrieved_at)
SELECT m.tenant_id,
       m.id,
       COALESCE(r.cnt, 0),
       r.last_ts
FROM public.memories m
LEFT JOIN (
    SELECT tenant_id, memory_id, COUNT(*)::integer AS cnt, MAX(retrieved_at) AS last_ts
    FROM public.memory_retrievals
    GROUP BY tenant_id, memory_id
) r ON r.tenant_id = m.tenant_id AND r.memory_id = m.id
WHERE m.tenant_id IS NOT NULL
ON CONFLICT (tenant_id, memory_id) DO NOTHING;

-- 4. Multi-worker per-(tenant_id, agent_id) lease table (PostgreSQL fallback when cache lease is unavailable).
CREATE TABLE IF NOT EXISTS public.distillation_leases (
    tenant_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant_id, agent_id)
);

-- 5. Enable & FORCE ROW LEVEL SECURITY + dual isolation/worker policies + role grants on new tables.
DO $$
DECLARE
    tbl text;
    has_app boolean;
    has_worker boolean;
    new_tables constant text[] := ARRAY[
        'memory_usage_stats',
        'distillation_leases'
    ];
BEGIN
    SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'engramory_app')
    INTO has_app;
    SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'engramory_worker')
    INTO has_worker;

    IF has_app THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.memory_usage_stats, public.distillation_leases TO engramory_app;
    END IF;
    IF has_worker THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.memory_usage_stats, public.distillation_leases TO engramory_worker;
    END IF;

    FOREACH tbl IN ARRAY new_tables LOOP
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', tbl);
        EXECUTE format('ALTER TABLE public.%I FORCE ROW LEVEL SECURITY', tbl);

        EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I', 'p_' || tbl || '_tenant_isolation', tbl);
        EXECUTE format(
            'CREATE POLICY %I ON public.%I FOR ALL TO PUBLIC '
            'USING (tenant_id = NULLIF(current_setting(''app.tenant_id'', true), '''')) '
            'WITH CHECK (tenant_id = NULLIF(current_setting(''app.tenant_id'', true), ''''))',
            'p_' || tbl || '_tenant_isolation',
            tbl
        );

        EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I', 'p_' || tbl || '_worker_sweep', tbl);
        IF has_worker THEN
            EXECUTE format(
                'CREATE POLICY %I ON public.%I FOR ALL TO engramory_worker '
                'USING (current_setting(''app.worker_sweep'', true) = ''on'' '
                '       OR tenant_id = NULLIF(current_setting(''app.tenant_id'', true), '''')) '
                'WITH CHECK (current_setting(''app.worker_sweep'', true) = ''on'' '
                '            OR tenant_id = NULLIF(current_setting(''app.tenant_id'', true), ''''))',
                'p_' || tbl || '_worker_sweep',
                tbl
            );
        END IF;
    END LOOP;
END $$;

COMMIT;
