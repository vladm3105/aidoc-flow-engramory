"""Per-call authorization — default deny (SPEC-01; ADR-06 fail-closed).

Pure and deterministic: no I/O, no clock. The surface layer writes the
AuditRecord for every decision (allow AND deny, EARS.01.03.b050).
"""

from __future__ import annotations

from dataclasses import dataclass

from engramory.core.models import SCOPES

PERSONA_ROLES = frozenset({"persona", "virtual-persona", "persona-copy"})
EXPLICIT_JUDGE_STEWARD_ROLES = frozenset(
    {
        "judge",
        "llm_judge",
        "llm-judge",
        "steward",
        "platform-steward",
        "domain-steward",
        "domain-judge",
        "platform-judge",
    }
)
JUDGE_STEWARD_ROLES = EXPLICIT_JUDGE_STEWARD_ROLES | frozenset(
    {"platform-admin", "domain-admin", "superuser"}
)
VALID_APPROVER_TYPES = frozenset({"llm_judge", "human", "steward"})
_AGENT_WRITE_CONFINED_ACTIONS = frozenset({"memory_add", "memory_ingest_event"})

# The closed set of authorizable actions (SPEC-01 exports). Anything else
# denies with 'unknown_action' — new tools must be added here deliberately.
KNOWN_ACTIONS = frozenset(
    {
        "memory_search",
        "memory_recent_episodes",
        "memory_add",
        "memory_feedback",
        "memory_forget",
        "memory_supersede",
        "memory_distill",
        "memory_ingest_event",
        "memory_learning_health",
        "memory_promote",
        "agent_profile_get",
        "agent_profile_upsert",
        "agent_roster_list",
        "agent_brain_export",
        "agent_brain_import",
        "agent_brain_compare",
        "agent_space_offboard",
        "knowledge_ingest",
        "knowledge_ingest_media",
        "knowledge_search",
        "knowledge_sync_git",
        "blob_put",
        "blob_get",
        "blob_head",
        "graph_neighbors",
        "context_slice",
        "blast_radius",
        "docs_ingest_runbook",
        "docs_slice_runbook",
        "docs_validate",
        "docs_check_drift",
        "docs_export_llms",
        "docs_smoke_run",
        "docs_tools_inventory",
        "docs_build_portal",
        "sdd_ingest",
        "sdd_validate_graph",
        "sdd_check_invariants",
        "sdd_lint_policy",
    }
)


@dataclass(frozen=True, slots=True)
class ActorContext:
    """The caller's identity and grants (SPEC-01 data model)."""

    agent_id: str
    project_id: str
    tenant_id: str
    scopes: frozenset[str]  # granted visibility levels per ADR-07
    domain_id: str | None = None  # optional department/domain focus for virtual employees
    agent_role: str | None = None  # functional role (persona, judge, steward, coder, etc.)
    roles: frozenset[str] = frozenset()  # verified OIDC/config role grants
    persona_instance_id: str | None = None  # non-None when bound to an isolated Persona copy

    @property
    def is_persona(self) -> bool:
        """True when caller is an isolated Virtual Persona copy (agent-scoped writes only)."""
        norm_role = (self.agent_role or "").strip().lower()
        norm_roles = {r.strip().lower() for r in self.roles if r and r.strip()}
        return bool(
            (self.persona_instance_id and self.persona_instance_id.strip())
            or norm_role in PERSONA_ROLES
            or (norm_roles & PERSONA_ROLES)
        )

    @property
    def is_judge_or_steward(self) -> bool:
        """True when caller holds an independent Judge or Steward role (never a Persona copy)."""
        if self.is_persona:
            return False
        norm_role = (self.agent_role or "").strip().lower()
        norm_roles = {r.strip().lower() for r in self.roles if r and r.strip()}
        return bool(norm_role in JUDGE_STEWARD_ROLES or (norm_roles & JUDGE_STEWARD_ROLES))


@dataclass(frozen=True, slots=True)
class TargetScope:
    """What the call wants to touch."""

    tenant_id: str
    scope: str  # agent | project | domain | space


@dataclass(frozen=True, slots=True)
class AuthzDecision:
    allowed: bool
    reason: str  # always non-empty — every decision is audited


def authorize(ctx: ActorContext, action: str, target: TargetScope) -> AuthzDecision:
    """Default deny; allow only a known action, same tenant, granted scope level."""
    if action not in KNOWN_ACTIONS:
        return AuthzDecision(allowed=False, reason="unknown_action")
    if target.tenant_id != ctx.tenant_id:
        return AuthzDecision(allowed=False, reason="out_of_scope")
    if target.scope not in SCOPES:
        return AuthzDecision(allowed=False, reason="unknown_scope")
    if target.scope not in ctx.scopes:
        return AuthzDecision(allowed=False, reason="scope_not_granted")
    if ctx.is_persona:
        if action in _AGENT_WRITE_CONFINED_ACTIONS and target.scope != "agent":
            return AuthzDecision(allowed=False, reason="persona_agent_scope_only")
        if action == "memory_promote":
            return AuthzDecision(allowed=False, reason="persona_cannot_promote")
    return AuthzDecision(allowed=True, reason="scope_granted")
