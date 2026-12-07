"""Static checks on the SQL migrations (no database required)."""

from __future__ import annotations

import re
from pathlib import Path

MIGRATIONS = Path(__file__).resolve().parents[1] / "db" / "migrations"


def test_migrations_exist_and_ordered() -> None:
    files = sorted(MIGRATIONS.glob("*.sql"))
    assert [f.name for f in files] == [
        "0001_init_memory.sql",
        "0002_add_domain_scope.sql",
        "0003_reconcile_contracts.sql",
        "0004_ambient_gateway_view.sql",
        "0005_pin_embeddings_hnsw.sql",
        "0006_resize_embeddings_1536.sql",
        "0007_graph_entities_canonical.sql",
        "0008_runbooks_and_doc_governance.sql",
        "0009_tenant_profiles_and_experience_dedup.sql",
        "0010_multimodal_rag_and_blob_cas.sql",
        "0011_wave_p0_isolation_and_rls.sql",
        "0012_wave_p1_cas_projects_and_dedup.sql",
        "0013_wave_p3_indexes_and_hygiene.sql",
        "0014_episode_index_and_usage_stats.sql",
        "0015_retention_and_audit_hygiene.sql",
    ]


def test_migration_0010_multimodal_blob_cas_invariants() -> None:
    """Migration 0010 defines kb_blobs, tiered 4 MiB chunk tables, STORAGE EXTERNAL, and ts_lex."""
    sql = (MIGRATIONS / "0010_multimodal_rag_and_blob_cas.sql").read_text()
    assert "CREATE TABLE IF NOT EXISTS kb_blobs" in sql
    assert "CREATE TABLE IF NOT EXISTS kb_blob_chunks" in sql
    assert "CREATE UNLOGGED TABLE IF NOT EXISTS kb_blob_chunks_large" in sql
    assert "SET STORAGE EXTERNAL" in sql
    assert "ts_blob_cold" in sql
    assert "ts_lex TSVECTOR GENERATED ALWAYS AS" in sql
    assert "idx_kb_sections_lex" in sql


def test_scope_columns_use_tenant_id_not_space_id() -> None:
    """Scope-model invariant (ADR-07): the isolation column is tenant_id."""
    init_sql = (MIGRATIONS / "0001_init_memory.sql").read_text()
    assert "tenant_id" in init_sql
    # 'space_id' must not appear as a column definition (it was renamed to
    # tenant_id). Word boundary so future tokens like 'namespace_id' don't trip it.
    assert not re.search(r"\bspace_id\b", init_sql)


def test_domain_scope_is_additive() -> None:
    domain_sql = (MIGRATIONS / "0002_add_domain_scope.sql").read_text()
    assert "ADD COLUMN IF NOT EXISTS domain_id" in domain_sql


def test_migration_0003_reconciles_contracts() -> None:
    """0003 closes the SPEC-vs-schema gaps found in the 2026-07-09 review."""
    sql = (MIGRATIONS / "0003_reconcile_contracts.sql").read_text()
    for token in (
        "content_hash",  # SPEC-02 Episode idempotency key
        "status",  # SPEC-04 quarantine (EARS.01.03.b800)
        "source_trust",  # ranking trust signal
        "ts_lex",  # SPEC-03 lexical leg
        "memory_retrievals",  # feedback loop
        "audit_records",  # SPEC-01 AuditRecord
        "kb_sections",  # SPEC-02 KBSection / ADR-08 boundary rule 1
    ):
        assert token in sql, f"0003 missing '{token}'"


def test_migration_0003_enforces_tenant_wall() -> None:
    """ADR-07: tenant_id is the hard boundary — schema-enforced from 0003 on."""
    sql = (MIGRATIONS / "0003_reconcile_contracts.sql").read_text()
    assert sql.count("ALTER COLUMN tenant_id SET NOT NULL") == 2  # episodes + memories
    assert "idx_memories_tenant_live" in sql


def test_migration_0004_ambient_gateway_view() -> None:
    """0004 exposes the immutable read-only view contract for platform-litellm-laya."""
    sql = (MIGRATIONS / "0004_ambient_gateway_view.sql").read_text()
    assert "v_ambient_memory_active" in sql
    assert "status = 'active'" in sql
    assert "valid_to IS NULL" in sql


def test_migration_0005_pin_embeddings_hnsw() -> None:
    """0005 pins vector(384) and creates HNSW indices safely with pre-alter sanitization."""
    sql = (MIGRATIONS / "0005_pin_embeddings_hnsw.sql").read_text()
    assert "vector(384)" in sql
    assert "idx_memories_embedding_hnsw" in sql
    assert "idx_kb_sections_embedding_hnsw" in sql
    assert "vector_dims(embedding) != 384" in sql
    assert "USING hnsw (embedding vector_cosine_ops)" in sql


def test_migration_0006_resize_embeddings_1536() -> None:
    """0006 resizes to vector(1536) for Qwen 8B / standard embeddings and rebuilds HNSW."""
    sql = (MIGRATIONS / "0006_resize_embeddings_1536.sql").read_text()
    assert "vector(1536)" in sql
    assert "idx_memories_embedding_hnsw" in sql
    assert "idx_kb_sections_embedding_hnsw" in sql
    assert "vector_dims(embedding) != 1536" in sql
    assert "USING hnsw (embedding vector_cosine_ops)" in sql
    assert "v_ambient_memory_active" in sql


def test_migration_0007_graph_entities_canonical() -> None:
    """0007 creates canonical graph_entities and graph_relations schema (ADR-01/03/05)."""
    sql = (MIGRATIONS / "0007_graph_entities_canonical.sql").read_text()
    assert "CREATE TABLE IF NOT EXISTS graph_entities" in sql
    assert "CREATE TABLE IF NOT EXISTS graph_relations" in sql
    assert "PRIMARY KEY (tenant_id, id)" in sql
    assert "uq_graph_relations UNIQUE (tenant_id, src_id, dst_id, rel_type)" in sql
    assert "ON DELETE CASCADE" in sql


def test_migration_0008_runbooks_and_doc_governance() -> None:
    """0008 creates kb_documents and kb_runbook_steps with composite tenant_id PKs."""
    sql = (MIGRATIONS / "0008_runbooks_and_doc_governance.sql").read_text()
    assert "CREATE TABLE IF NOT EXISTS kb_documents" in sql
    assert "CREATE TABLE IF NOT EXISTS kb_runbook_steps" in sql
    assert "PRIMARY KEY (tenant_id, doc_id)" in sql
    assert "PRIMARY KEY (tenant_id, step_uid)" in sql
    assert "CONSTRAINT chk_green_readonly" in sql
    assert "DROP TRIGGER IF EXISTS trg_kb_documents_updated_at" in sql


def test_migration_0009_tenant_profiles_and_experience_dedup() -> None:
    """0009 adds tenant_id to agent_profiles and creates uq_episodes_event_id."""
    sql = (MIGRATIONS / "0009_tenant_profiles_and_experience_dedup.sql").read_text()
    assert "ADD COLUMN IF NOT EXISTS tenant_id TEXT NOT NULL DEFAULT 'default'" in sql
    assert "PRIMARY KEY (tenant_id, agent_id)" in sql
    assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_episodes_event_id" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_episodes_tenant_project_ts" in sql


def test_migration_0011_wave_p0_isolation_and_rls() -> None:
    """0011 enforces FORCE RLS on 14 canonical tables, security_invoker view, and composite PK."""
    sql = (MIGRATIONS / "0011_wave_p0_isolation_and_rls.sql").read_text()
    down_sql = (MIGRATIONS / "down" / "0011_wave_p0_isolation_and_rls.sql").read_text()
    assert "FORCE ROW LEVEL SECURITY" in sql
    assert "DROP POLICY IF EXISTS" in down_sql
    assert "NO FORCE ROW LEVEL SECURITY" in down_sql
    assert "security_invoker = true" in sql
    assert "PRIMARY KEY (tenant_id, doc_id, step_uid)" in sql
    assert "applied_delta DOUBLE PRECISION NOT NULL DEFAULT 0.0" in sql
    assert "NULLIF(current_setting(''app.tenant_id'', true), '''')" in sql
    for table in (
        "agent_profiles",
        "episodes",
        "memories",
        "consolidation_runs",
        "memory_retrievals",
        "audit_records",
        "kb_sections",
        "graph_entities",
        "graph_relations",
        "kb_documents",
        "kb_runbook_steps",
        "kb_blobs",
        "kb_blob_chunks",
        "kb_blob_chunks_large",
    ):
        assert f"'{table}'" in sql


def test_migration_0012_wave_p1_cas_projects_and_dedup() -> None:
    """0012 creates kb_blob_projects/kb_blob_aliases with FORCE RLS, backfill, and event index."""
    sql = (MIGRATIONS / "0012_wave_p1_cas_projects_and_dedup.sql").read_text()
    down_sql = (MIGRATIONS / "down" / "0012_wave_p1_cas_projects_and_dedup.sql").read_text()
    assert "CREATE TABLE IF NOT EXISTS public.kb_blob_projects" in sql
    assert "CREATE TABLE IF NOT EXISTS public.kb_blob_aliases" in sql
    assert "INSERT INTO public.kb_blob_projects" in sql
    assert "FORCE ROW LEVEL SECURITY" in sql
    assert "uq_episodes_event_id" in sql
    assert "agent_id" in sql
    assert "NULLIF(metadata->>'event_id', '') IS NOT NULL" in sql
    assert "DROP TABLE IF EXISTS public.kb_blob_projects" in down_sql
    assert "DROP TABLE IF EXISTS public.kb_blob_aliases" in down_sql
    assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_episodes_event_id" in down_sql


def test_migration_0013_wave_p3_indexes_and_hygiene() -> None:
    """0013 adds hot-path indexes, kb_blobs trigger, nullable embedding_model, and blob FK."""
    sql = (MIGRATIONS / "0013_wave_p3_indexes_and_hygiene.sql").read_text()
    down_sql = (MIGRATIONS / "down" / "0013_wave_p3_indexes_and_hygiene.sql").read_text()
    assert "BEGIN;" in sql and "SET LOCAL lock_timeout = '5s';" in sql and "COMMIT;" in sql
    assert "BEGIN;" in down_sql and "SET LOCAL lock_timeout = '5s';" in down_sql
    for idx_name in (
        "idx_memories_tenant_domain_live",
        "idx_memories_tenant_variant_live",
        "idx_kb_sections_tenant_doc_ver",
        "idx_memory_retrievals_tenant_mem",
        "idx_audit_records_tenant_ts",
        "idx_kb_blobs_status_updated",
    ):
        assert idx_name in sql
        assert f"DROP INDEX IF EXISTS {idx_name}" in down_sql
    assert "set_kb_blobs_updated_at" in sql
    assert "DROP TRIGGER IF EXISTS trg_kb_blobs_updated_at ON kb_blobs" in sql
    assert "ALTER TABLE memories ALTER COLUMN embedding_model DROP NOT NULL" in sql
    assert "fk_kb_sections_blob" in sql
    assert "ON DELETE SET NULL (blob_sha256)" in sql
    assert "DROP CONSTRAINT IF EXISTS fk_kb_sections_blob" in down_sql
    assert "DROP FUNCTION IF EXISTS set_kb_blobs_updated_at()" in down_sql
    assert "ALTER TABLE memories ALTER COLUMN embedding_model SET NOT NULL" in down_sql


def test_migration_0014_episode_index_and_usage_stats() -> None:
    """0014 adds episode/variant indexes, memory_usage_stats, and distillation_leases."""
    sql = (MIGRATIONS / "0014_episode_index_and_usage_stats.sql").read_text()
    down_sql = (MIGRATIONS / "down" / "0014_episode_index_and_usage_stats.sql").read_text()
    assert "BEGIN;" in sql and "SET LOCAL lock_timeout = '5s';" in sql and "COMMIT;" in sql
    assert "BEGIN;" in down_sql and "SET LOCAL lock_timeout = '5s';" in down_sql
    assert "idx_memories_tenant_agent_episode_id" in sql
    assert "uq_memories_episode_variant" in sql
    assert "CREATE TABLE IF NOT EXISTS public.memory_usage_stats" in sql
    assert "CREATE TABLE IF NOT EXISTS public.distillation_leases" in sql
    assert "INSERT INTO public.memory_usage_stats" in sql
    assert sql.index("INSERT INTO public.memory_usage_stats") < sql.index(
        "ALTER TABLE public.%I FORCE ROW LEVEL SECURITY"
    )
    assert "p_' || tbl || '_tenant_isolation" in sql
    assert "p_' || tbl || '_worker_sweep" in sql
    assert "engramory_app" in sql and "engramory_worker" in sql
    assert "DROP TABLE IF EXISTS public.distillation_leases;" in down_sql
    assert "DROP TABLE IF EXISTS public.memory_usage_stats;" in down_sql
    assert "DROP INDEX IF EXISTS uq_memories_episode_variant;" in down_sql
    assert "DROP INDEX IF EXISTS idx_memories_tenant_agent_episode_id;" in down_sql


def test_migration_0015_retention_and_audit_hygiene() -> None:
    """0015 adds retention indexes and ON DELETE SET NULL supersedes FK."""
    sql = (MIGRATIONS / "0015_retention_and_audit_hygiene.sql").read_text()
    down_sql = (MIGRATIONS / "down" / "0015_retention_and_audit_hygiene.sql").read_text()
    assert "BEGIN;" in sql and "SET LOCAL lock_timeout = '5s';" in sql and "COMMIT;" in sql
    assert "BEGIN;" in down_sql and "SET LOCAL lock_timeout = '5s';" in down_sql
    assert "idx_memories_tenant_superseded_valid_to" in sql
    assert "idx_memory_retrievals_tenant_retrieved_at" in sql
    assert "fk_memories_supersedes" in sql
    assert "ON DELETE SET NULL" in sql
    assert "DROP CONSTRAINT IF EXISTS fk_memories_supersedes" in down_sql
    assert "DROP INDEX IF EXISTS idx_memory_retrievals_tenant_retrieved_at;" in down_sql
    assert "DROP INDEX IF EXISTS idx_memories_tenant_superseded_valid_to;" in down_sql
