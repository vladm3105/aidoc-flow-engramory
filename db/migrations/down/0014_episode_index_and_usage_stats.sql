-- Down migration for 0014 — Episode Provenance Indexes, Variant Uniqueness, Memory Usage Stats & Distillation Leases
-- Reverses 0014_episode_index_and_usage_stats.sql safely inside a bounded lock_timeout transaction.
-- Requires SUPERUSER or BYPASSRLS role when non-empty FORCE RLS tables are modified.

BEGIN;
SET LOCAL lock_timeout = '5s';

DROP TABLE IF EXISTS public.distillation_leases;
DROP TABLE IF EXISTS public.memory_usage_stats;
DROP INDEX IF EXISTS uq_memories_episode_variant;
DROP INDEX IF EXISTS idx_memories_tenant_agent_episode_id;

COMMIT;
