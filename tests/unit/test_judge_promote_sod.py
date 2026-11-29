"""Unit tests for Judge-gated cross-agent memory_promote SoD & Persona confinement."""

from __future__ import annotations

import hashlib
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from engramory.access.authz import ActorContext, TargetScope, authorize
from engramory.access.jwt_auth import AuthenticationError, TokenClaims, claims_to_actor_context
from engramory.access.surface import (
    AccessSurface,
    AuthzError,
    GovernedWriteRejected,
    _compute_judge_verdict_sha256,
)
from engramory.core.models import Memory, ValidationError
from engramory.core.repository import Repository
from engramory.mcp.server import McpServer


def _make_memory(
    *,
    memory_id: str = "mem-persona-1",
    agent_id: str | None = "persona-coder-01",
    project_id: str | None = "proj-alpha",
    domain_id: str | None = "engineering",
    tenant_id: str = "aidoc",
    scope: str = "agent",
    provenance: dict[str, Any] | None = None,
) -> Memory:
    return Memory(
        id=memory_id,
        content_raw="Always validate X-Paperclip-Lease-Epoch before PR merge.",
        summary="Validate lease epoch before merge.",
        type="procedural",
        embedding_model="text-embedding-3-small",
        embedding_dims=1536,
        provenance=provenance
        if provenance is not None
        else {
            "agent_role": "persona",
            "persona_instance_id": "persona-coder-01",
            "brain_variant": "default",
        },
        agent_id=agent_id,
        project_id=project_id,
        domain_id=domain_id,
        tenant_id=tenant_id,
        scope=scope,
        confidence=0.88,
    )


def _mock_repo(source_memory: Memory) -> MagicMock:
    repo = MagicMock(spec=Repository)
    repo.record_audit = AsyncMock(return_value=None)
    repo.get_memory = AsyncMock(return_value=source_memory)
    repo.find_existing_promoted_memory = AsyncMock(return_value=None)
    repo.upsert_memory = AsyncMock(return_value="mem-promoted-1")
    repo.add_episode = AsyncMock(return_value="ep-1")
    return repo


def _judge_ctx(**overrides: object) -> ActorContext:
    kwargs: dict[str, Any] = {
        "agent_id": "judge-gemini-01",
        "project_id": "governance",
        "tenant_id": "aidoc",
        "domain_id": None,
        "scopes": frozenset({"agent", "project", "domain", "space"}),
        "agent_role": "judge",
        "roles": frozenset({"judge"}),
    }
    kwargs.update(overrides)
    return ActorContext(**kwargs)


def _persona_ctx(**overrides: object) -> ActorContext:
    kwargs: dict[str, Any] = {
        "agent_id": "persona-coder-01",
        "project_id": "proj-alpha",
        "tenant_id": "aidoc",
        "domain_id": "engineering",
        "scopes": frozenset({"agent", "project"}),
        "agent_role": "persona",
        "roles": frozenset({"persona"}),
        "persona_instance_id": "persona-coder-01",
    }
    kwargs.update(overrides)
    return ActorContext(**kwargs)


def test_authz_persona_write_confinement_and_read_access() -> None:
    persona = _persona_ctx()
    assert persona.is_persona is True
    assert persona.is_judge_or_steward is False

    # Allowed: agent-scoped writes and project-scoped reads / CAS artifact handoffs
    assert authorize(persona, "memory_add", TargetScope("aidoc", "agent")).allowed is True
    assert authorize(persona, "memory_ingest_event", TargetScope("aidoc", "agent")).allowed is True
    assert authorize(persona, "memory_search", TargetScope("aidoc", "project")).allowed is True
    assert authorize(persona, "blob_put", TargetScope("aidoc", "project")).allowed is True

    # Denied: shared writes & self-promotion
    for action, scope in (
        ("memory_add", "project"),
        ("memory_ingest_event", "project"),
        ("memory_promote", "project"),
    ):
        dec = authorize(persona, action, TargetScope("aidoc", scope))
        assert dec.allowed is False
        assert "persona_" in dec.reason


def test_jwt_claims_to_actor_context_persona_and_judge_roles() -> None:
    # 1. Persona JWT stays confined and ignores admin/superuser escalation
    persona_claims = TokenClaims(
        sub="sub-persona",
        iss="iss",
        aud="aud",
        exp=9999999999,
        raw_claims={
            "agent_id": "persona-coder-01",
            "persona_instance_id": "persona-coder-01",
            "agent_role": "persona",
            "tenant_id": "aidoc",
            "projects": ["proj-alpha"],
            "groups": ["persona", "domain-admin"],
            "is_superuser": True,
        },
    )
    p_ctx = claims_to_actor_context(persona_claims)
    assert p_ctx.is_persona is True
    assert p_ctx.is_judge_or_steward is False
    assert p_ctx.scopes == frozenset({"agent", "project"})
    assert p_ctx.persona_instance_id == "persona-coder-01"

    # 2. Conflicting persona + judge role in JWT fails closed
    conflict_claims = TokenClaims(
        sub="sub-conflict",
        iss="iss",
        aud="aud",
        exp=9999999999,
        raw_claims={
            "agent_id": "bad-actor",
            "agent_role": "persona",
            "tenant_id": "aidoc",
            "projects": ["proj-alpha"],
            "roles": ["judge"],
        },
    )
    with pytest.raises(AuthenticationError, match="Conflicting persona and judge"):
        claims_to_actor_context(conflict_claims)

    # 3. Malformed persona_instance_id / agent_role fail closed
    with pytest.raises(AuthenticationError, match="persona_instance_id"):
        claims_to_actor_context(
            TokenClaims(
                sub="s1",
                iss="iss",
                aud="aud",
                exp=9999999999,
                raw_claims={
                    "tenant_id": "aidoc",
                    "projects": ["proj-alpha"],
                    "persona_instance_id": 123,
                },
            )
        )
    with pytest.raises(AuthenticationError, match="agent_role"):
        claims_to_actor_context(
            TokenClaims(
                sub="s1",
                iss="iss",
                aud="aud",
                exp=9999999999,
                raw_claims={
                    "tenant_id": "aidoc",
                    "projects": ["proj-alpha"],
                    "agent_role": ["judge"],
                },
            )
        )

    # 4. Judge JWT gets full Judge/Steward grants
    judge_claims = TokenClaims(
        sub="sub-judge",
        iss="iss",
        aud="aud",
        exp=9999999999,
        raw_claims={
            "agent_id": "judge-gemini-01",
            "agent_role": "llm_judge",
            "tenant_id": "aidoc",
            "projects": ["governance"],
            "roles": ["judge"],
        },
    )
    j_ctx = claims_to_actor_context(judge_claims)
    assert j_ctx.is_judge_or_steward is True
    assert j_ctx.is_persona is False
    assert j_ctx.scopes == frozenset({"agent", "project", "domain", "space"})

    # 5. Domain steward gets domain scope, not space
    dom_steward_claims = TokenClaims(
        sub="sub-dom-steward",
        iss="iss",
        aud="aud",
        exp=9999999999,
        raw_claims={
            "agent_id": "steward-eng-01",
            "tenant_id": "aidoc",
            "projects": ["proj-alpha"],
            "roles": ["domain-steward"],
        },
    )
    ds_ctx = claims_to_actor_context(dom_steward_claims)
    assert ds_ctx.is_judge_or_steward is True
    assert ds_ctx.scopes == frozenset({"agent", "project", "domain"})


@pytest.mark.asyncio
async def test_persona_memory_add_stamps_metadata_and_blocks_shared_writes() -> None:
    repo = _mock_repo(_make_memory())
    surface = AccessSurface(repo)
    persona = _persona_ctx()

    ep_id = await surface.memory_add(persona, content="Scoped persona lesson", scope="agent")
    assert ep_id == "ep-1"
    saved_ep = repo.add_episode.await_args.args[0]
    assert saved_ep.metadata["agent_role"] == "persona"
    assert saved_ep.metadata["persona_instance_id"] == "persona-coder-01"

    with pytest.raises(AuthzError, match="persona_agent_scope_only"):
        await surface.memory_add(persona, content="Attempt project write", scope="project")

    with pytest.raises(AuthzError, match="persona_cannot_promote"):
        await surface.memory_promote(
            persona,
            memory_id="mem-persona-1",
            target_scope="project",
            evidence_ref="pc-task-1215",
        )


@pytest.mark.asyncio
async def test_cross_agent_judge_promote_success_and_provenance() -> None:
    src = _make_memory()
    repo = _mock_repo(src)
    surface = AccessSurface(repo)
    judge = _judge_ctx()

    attestation = {
        "memory_id": "mem-persona-1",
        "target_scope": "domain",
        "source_agent_id": "persona-coder-01",
        "judge_agent_id": "judge-gemini-01",
        "approver_type": "llm_judge",
        "verdict": "approved",
        "generator_model": "anthropic/claude-sonnet-4-6",
        "judge_model": "google/gemini-2.5-pro",
    }
    verdict_sha = _compute_judge_verdict_sha256(attestation)

    res = await surface.memory_promote(
        judge,
        memory_id="mem-persona-1",
        target_scope="domain",
        evidence_ref="pc-task-1215",
        judge_verdict_sha256=verdict_sha,
        approver_type="llm_judge",
        judge_attestation=attestation,
    )

    assert res["promoted_memory_id"] == "mem-promoted-1"
    assert res["target_scope"] == "domain"
    assert res["domain_id"] == "engineering"
    assert res["approver_type"] == "llm_judge"
    assert res["judge_verdict_sha256"] == verdict_sha
    assert res["cross_agent_sod_verified"] is True

    promoted_mem = repo.upsert_memory.await_args.args[0]
    assert promoted_mem.scope == "domain"
    assert promoted_mem.domain_id == "engineering"
    assert promoted_mem.agent_id == "persona-coder-01"
    assert promoted_mem.provenance["promoted_from_agent_id"] == "persona-coder-01"
    assert promoted_mem.provenance["promoted_by_agent_id"] == "judge-gemini-01"
    assert promoted_mem.provenance["approver_type"] == "llm_judge"
    assert promoted_mem.provenance["judge_verdict_sha256"] == verdict_sha
    assert promoted_mem.provenance["cross_agent_sod_verified"] is True


@pytest.mark.asyncio
async def test_cross_agent_judge_promote_defaults_project_from_source() -> None:
    src = _make_memory(project_id="proj-alpha")
    repo = _mock_repo(src)
    surface = AccessSurface(repo)
    judge = _judge_ctx(project_id="governance")
    verdict_sha = hashlib.sha256(b"verdict-project-promo").hexdigest()

    res = await surface.memory_promote(
        judge,
        memory_id="mem-persona-1",
        target_scope="project",
        evidence_ref="pc-task-1215",
        judge_verdict_sha256=f"sha256:{verdict_sha}",
        approver_type="steward",
    )
    assert res["project_id"] == "proj-alpha"
    assert res["judge_verdict_sha256"] == verdict_sha
    assert res["approver_type"] == "steward"


@pytest.mark.asyncio
async def test_cross_agent_promote_sod_and_attestation_rejections() -> None:
    src = _make_memory()
    repo = _mock_repo(src)
    surface = AccessSurface(repo)
    valid_sha = hashlib.sha256(b"valid-verdict").hexdigest()

    # 1. Peer without Judge/Steward role cannot cross-agent promote even with sha256
    peer = ActorContext(
        agent_id="peer-coder-02",
        project_id="proj-alpha",
        tenant_id="aidoc",
        domain_id="engineering",
        scopes=frozenset({"agent", "project", "domain"}),
    )
    with pytest.raises(AuthzError, match="out_of_scope"):
        await surface.memory_promote(
            peer,
            memory_id="mem-persona-1",
            target_scope="domain",
            evidence_ref="pc-task-1215",
            judge_verdict_sha256=valid_sha,
            approver_type="llm_judge",
        )

    # 2. Same-agent Judge cannot judge/promote own memory (SoD)
    self_judge = _judge_ctx(agent_id="persona-coder-01")
    with pytest.raises(GovernedWriteRejected, match="SoD violation"):
        await surface.memory_promote(
            self_judge,
            memory_id="mem-persona-1",
            target_scope="project",
            evidence_ref="pc-task-1215",
            judge_verdict_sha256=valid_sha,
            approver_type="llm_judge",
        )

    # 3. Synthetic context without persona role is still blocked from persona self-promote
    synthetic_self = ActorContext(
        agent_id="persona-coder-01",
        project_id="proj-alpha",
        tenant_id="aidoc",
        domain_id="engineering",
        scopes=frozenset({"agent", "project"}),
    )
    with pytest.raises(AuthzError, match="persona cannot self-promote"):
        await surface.memory_promote(
            synthetic_self,
            memory_id="mem-persona-1",
            target_scope="project",
            evidence_ref="pc-task-1215",
        )

    judge = _judge_ctx()

    # 4. Missing approver_type
    with pytest.raises(GovernedWriteRejected, match="approver_type"):
        await surface.memory_promote(
            judge,
            memory_id="mem-persona-1",
            target_scope="project",
            evidence_ref="pc-task-1215",
            judge_verdict_sha256=valid_sha,
        )

    # 5. Invalid approver_type
    with pytest.raises(GovernedWriteRejected, match="invalid approver_type"):
        await surface.memory_promote(
            judge,
            memory_id="mem-persona-1",
            target_scope="project",
            evidence_ref="pc-task-1215",
            judge_verdict_sha256=valid_sha,
            approver_type="self",
        )

    # 6. Missing or malformed/zero judge_verdict_sha256
    with pytest.raises(GovernedWriteRejected, match="judge_verdict_sha256"):
        await surface.memory_promote(
            judge,
            memory_id="mem-persona-1",
            target_scope="project",
            evidence_ref="pc-task-1215",
            approver_type="llm_judge",
        )
    for bad_sha in ("not-a-sha", "0" * 64):
        with pytest.raises(GovernedWriteRejected, match="invalid judge_verdict_sha256"):
            await surface.memory_promote(
                judge,
                memory_id="mem-persona-1",
                target_scope="project",
                evidence_ref="pc-task-1215",
                judge_verdict_sha256=bad_sha,
                approver_type="llm_judge",
            )

    # 7. Conflicting judge_verdict_sha256 and verdict_sha256
    with pytest.raises(ValidationError, match="Conflicting"):
        await surface.memory_promote(
            judge,
            memory_id="mem-persona-1",
            target_scope="project",
            evidence_ref="pc-task-1215",
            judge_verdict_sha256=valid_sha,
            verdict_sha256="b" * 64,
            approver_type="llm_judge",
        )

    # 8. Tampered attestation digest
    att = {
        "memory_id": "mem-persona-1",
        "target_scope": "project",
        "source_agent_id": "persona-coder-01",
        "judge_agent_id": "judge-gemini-01",
        "approver_type": "llm_judge",
        "verdict": "approved",
    }
    with pytest.raises(GovernedWriteRejected, match="integrity check failed"):
        await surface.memory_promote(
            judge,
            memory_id="mem-persona-1",
            target_scope="project",
            evidence_ref="pc-task-1215",
            judge_verdict_sha256=valid_sha,
            approver_type="llm_judge",
            judge_attestation=att,
        )

    # 9. Attestation replay / wrong verdict / same model family SoD
    bad_atts: list[tuple[dict[str, Any], str]] = [
        ({**att, "memory_id": "mem-other"}, "memory_id mismatch"),
        ({**att, "target_scope": "space"}, "target_scope mismatch"),
        ({**att, "source_agent_id": "other-agent"}, "source_agent_id mismatch"),
        ({**att, "judge_agent_id": "persona-coder-01"}, "judge_agent_id SoD mismatch"),
        ({**att, "verdict": "rejected"}, "verdict not approved"),
        (
            {
                **att,
                "generator_model": "google/gemini-2.5-flash",
                "judge_model": "google/gemini-2.5-pro",
            },
            "cross-family",
        ),
    ]
    for bad_att, msg in bad_atts:
        digest = _compute_judge_verdict_sha256(bad_att)
        with pytest.raises(GovernedWriteRejected, match=msg):
            await surface.memory_promote(
                judge,
                memory_id="mem-persona-1",
                target_scope="project",
                evidence_ref="pc-task-1215",
                judge_verdict_sha256=digest,
                approver_type="llm_judge",
                judge_attestation=bad_att,
            )

    # 10. Domain-bounded steward cannot promote across project/domain boundaries
    dom_steward = _judge_ctx(
        agent_id="steward-eng-01",
        project_id="proj-other",
        domain_id="billing",
        scopes=frozenset({"agent", "project", "domain"}),
        agent_role="domain-steward",
        roles=frozenset({"domain-steward"}),
    )
    with pytest.raises(AuthzError, match="out_of_scope"):
        await surface.memory_promote(
            dom_steward,
            memory_id="mem-persona-1",
            target_scope="domain",
            evidence_ref="pc-task-1215",
            judge_verdict_sha256=valid_sha,
            approver_type="steward",
        )


@pytest.mark.asyncio
async def test_mcp_memory_promote_forwards_verdict_and_preserves_role() -> None:
    src = _make_memory()
    repo = _mock_repo(src)
    surface = AccessSurface(repo)
    judge = _judge_ctx()
    mcp = McpServer(surface, judge)

    verdict_sha = hashlib.sha256(b"mcp-verdict").hexdigest()
    res = await mcp.handle_call_tool(
        "memory_promote",
        {
            "memory_id": "mem-persona-1",
            "target_scope": "space",
            "evidence_ref": "pc-task-1215",
            "verdict_sha256": verdict_sha,
            "approver_type": "llm_judge",
            "project_id": "override-proj",
        },
    )
    assert res.get("isError") is not True
    payload = json.loads(res["content"][0]["text"])
    assert payload["target_scope"] == "space"
    assert payload["judge_verdict_sha256"] == verdict_sha
    assert payload["approver_type"] == "llm_judge"
    assert payload["cross_agent_sod_verified"] is True

    # Persona context preserved across project_id override in dev mode
    persona_mcp = McpServer(surface, _persona_ctx())
    deny_res = await persona_mcp.handle_call_tool(
        "memory_add",
        {"content": "blocked", "scope": "project", "project_id": "other-proj"},
    )
    assert deny_res["isError"] is True
    assert "persona_agent_scope_only" in deny_res["content"][0]["text"]


@pytest.mark.asyncio
async def test_cross_agent_judge_promote_idempotent_replay() -> None:
    verdict_sha = hashlib.sha256(b"replay-verdict").hexdigest()
    existing = _make_memory(
        memory_id="mem-promoted-existing",
        scope="domain",
        provenance={
            "promoted_from_memory_id": "mem-persona-1",
            "approver_type": "llm_judge",
            "judge_verdict_sha256": verdict_sha,
        },
    )
    repo = _mock_repo(_make_memory())
    repo.find_existing_promoted_memory = AsyncMock(return_value=existing)
    surface = AccessSurface(repo)
    judge = _judge_ctx()

    replay = await surface.memory_promote(
        judge,
        memory_id="mem-persona-1",
        target_scope="domain",
        evidence_ref="pc-task-1215",
        judge_verdict_sha256=verdict_sha,
        approver_type="llm_judge",
    )
    assert replay["idempotent_replay"] is True
    assert replay["promoted_memory_id"] == "mem-promoted-existing"
    assert replay["approver_type"] == "llm_judge"
    assert replay["judge_verdict_sha256"] == verdict_sha


def test_cli_memory_promote_forwards_judge_flags(tmp_path: Any, monkeypatch: Any) -> None:
    from unittest.mock import patch

    from engramory import cli as cli_mod
    from engramory.cli import main as cli_main

    verdict_sha = hashlib.sha256(b"cli-verdict").hexdigest()
    judge = _judge_ctx()
    monkeypatch.setenv("ENGRAMORY_PROFILE", "dev")
    fake_surface = MagicMock()
    fake_surface.memory_promote = AsyncMock(
        return_value={
            "source_memory_id": "mem-persona-1",
            "promoted_memory_id": "mem-promoted-1",
            "target_scope": "domain",
            "approver_type": "llm_judge",
            "judge_verdict_sha256": verdict_sha,
        }
    )
    cfg = cli_mod.CliConfig(ctx=judge, dsn="postgresql://127.0.0.1:5432/db", path=tmp_path)
    with (
        patch.object(cli_mod, "_load_config", return_value=cfg),
        patch.object(cli_mod, "Repository"),
        patch.object(cli_mod, "AccessSurface", return_value=fake_surface),
    ):
        rc = cli_main(
            [
                "memory",
                "promote",
                "--memory-id",
                "mem-persona-1",
                "--target-scope",
                "domain",
                "--evidence-ref",
                "pc-task-1215",
                "--judge-verdict-sha256",
                verdict_sha,
                "--approver-type",
                "llm_judge",
            ]
        )
    assert rc == 0
    assert fake_surface.memory_promote.await_args.kwargs["judge_verdict_sha256"] == verdict_sha
    assert fake_surface.memory_promote.await_args.kwargs["approver_type"] == "llm_judge"
