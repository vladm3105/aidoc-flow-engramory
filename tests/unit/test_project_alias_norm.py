"""Unit tests for soft project alias normalization (PLAN-pl-a90e2adc TASK-5a)."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from engramory.access import (
    LEGACY_PROJECT_ALIASES,
    AccessSurface,
    ActorContext,
    normalize_project_alias,
)
from engramory.access.surface import _compute_passport_sha256
from engramory.core.models import AgentProfile, Memory
from engramory.core.repository import Repository


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # platform-core canonical and aliases
        ("platform-core", "platform-core"),
        ("  Platform-Core  ", "platform-core"),
        ("platform-paperclip", "platform-core"),
        ("PAPERCLIP", "platform-core"),
        ("platform-engramory", "platform-core"),
        ("aidoc-flow-engramory", "platform-core"),
        ("platform-temporal", "platform-core"),
        ("litellm-laya", "platform-core"),
        ("platform-litellm-laya", "platform-core"),
        ("platform-stage-ops", "platform-core"),
        ("platform-edge-gateway", "platform-core"),
        ("vladm3105/platform-paperclip", "platform-core"),
        ("  VLADM3105/platform-temporal  ", "platform-core"),
        # aiops canonical and aliases
        ("aiops", "aiops"),
        ("aiops-flow", "aiops"),
        ("aiops-synchora", "aiops"),
        ("aiops-saas-stewards", "aiops"),
        ("aiops-harness", "aiops"),
        ("aidoc-flow-support-desk", "aiops"),
        ("aiops-edge-runner", "aiops"),
        ("aiops-voice-gateway", "aiops"),
        ("vladm3105/aiops-harness", "aiops"),
        # b-local canonical and aliases
        ("b-local", "b-local"),
        ("b-local-privy", "b-local"),
        ("beelocal", "b-local"),
        ("b-local-agent", "b-local"),
        ("b-local-core", "b-local"),
        ("b-local-docs", "b-local"),
        ("b-local-telegram-ui", "b-local"),
        ("b_local-website", "b-local"),
        ("vladm3105/b-local-privy", "b-local"),
        # security canonical and alias
        ("security", "security"),
        ("platform-security", "security"),
        ("vladm3105/platform-security", "security"),
    ],
)
def test_normalize_known_aliases_to_virtual_project(raw: str, expected: str) -> None:
    assert normalize_project_alias(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        # Unknown, customer, demo, legacy exact test project IDs
        "Customer-Acme",
        "acme-payments",
        "globex-checkout",
        "demo-space-1",
        "proj-1",
        "engramory",
        "other-org/platform-paperclip",
        "  Unmapped-Project  ",
        # Tenant/namespace slugs are not repo aliases and must stay verbatim
        "aidoc",
        "platform",
        # PLAN-024 virtual-employee identifiers
        "agent-support-01",
        "staff-dev-core",
        "persona:billing-02",
        "ve-alice-123",
    ],
)
def test_unknown_customer_demo_and_virtual_employee_ids_pass_through(raw: str) -> None:
    assert normalize_project_alias(raw) == raw


def test_none_and_empty_stay_unchanged() -> None:
    assert normalize_project_alias(None) is None
    assert normalize_project_alias("") == ""
    assert normalize_project_alias("   ") == "   "


def test_legacy_project_aliases_is_immutable() -> None:
    mutable = cast(Any, LEGACY_PROJECT_ALIASES)
    with pytest.raises(TypeError):
        mutable["custom-demo"] = "aiops"


def test_surface_has_no_aiops_harness_import() -> None:
    surface_path = (
        Path(__file__).resolve().parents[2] / "src" / "engramory" / "access" / "surface.py"
    )
    tree = ast.parse(surface_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("aiops_harness")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("aiops_harness")


@pytest.mark.asyncio
async def test_brain_export_scrubs_alias_and_canonical_project_slug() -> None:
    ctx = ActorContext(
        agent_id="staff-dev-core",
        project_id="platform-paperclip",
        tenant_id="tenant-plat",
        domain_id="engineering",
        scopes=frozenset({"agent", "project"}),
    )
    mem = Memory(
        id="mem-alias-1",
        agent_id="staff-dev-core",
        tenant_id="tenant-plat",
        project_id="platform-temporal",
        domain_id="engineering",
        scope="agent",
        type="procedural",
        summary="Check platform-paperclip and platform-core queues before platform-temporal retry.",
        content_raw="Origin: platform-paperclip / platform-core / platform-temporal",
        embedding_model="text-embedding-3-small",
        confidence=0.9,
        provenance={"brain_variant": "default"},
    )
    repo = AsyncMock()
    repo.record_audit = AsyncMock(return_value=None)
    repo.get_agent_profile = AsyncMock(
        return_value=AgentProfile(
            agent_id="staff-dev-core",
            display_name="Dev Staff",
            tenant_id="tenant-plat",
            standing_preferences={
                "agent_type": "agent-dev",
                "note": "Configured for platform-paperclip under platform-core",
            },
        )
    )
    repo.get_memories = AsyncMock(return_value=[mem])
    surface = AccessSurface(cast(Repository, repo))

    passport = await surface.agent_brain_export(ctx, domain_id="engineering")
    assert passport["passport_sha256"] == _compute_passport_sha256(passport)
    skill = passport["skills"][0]
    for leaked in ("platform-paperclip", "platform-core", "platform-temporal"):
        assert leaked not in skill["summary"]
        assert leaked not in skill["content_raw"]
    assert "platform-core" not in passport["standing_preferences"]["note"]


@pytest.mark.asyncio
async def test_surface_preserves_exact_project_id_for_repo_queries() -> None:
    ctx = ActorContext(
        agent_id="agent-eng",
        project_id="platform-engramory",
        tenant_id="t-eng",
        scopes=frozenset({"agent", "project"}),
    )
    repo = AsyncMock()
    repo.record_audit = AsyncMock(return_value=None)
    repo.find_neighbors = AsyncMock(return_value=[])
    repo.get_memories = AsyncMock(return_value=[])
    repo.log_retrievals = AsyncMock(return_value=[])
    surface = AccessSurface(cast(Repository, repo))

    await surface.graph_neighbors(ctx, id="SPEC-01", scope="project")
    assert repo.find_neighbors.await_args.kwargs["project_id"] == "platform-engramory"

    await surface.memory_search(ctx, "hello", scope="project", include_recent_l1=False)
    assert repo.get_memories.await_args.kwargs["project_id"] == "platform-engramory"
