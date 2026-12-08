"""The ``engramory`` CLI — the ADR-10 dev/CI face over AccessSurface (SPEC-07).

A thin binding: this module constructs ActorContext from local config, parses
arguments, and maps errors to exit codes — every memory/knowledge operation
goes through AccessSurface (authorize -> audit -> execute). ``memory distill``
and ``status`` are dev-tier ops commands (worker/count plumbing), not SPEC-01
agent tools.

Exit codes (SPEC-07, adopted from the interlog convention):
    0  success
    1  fail-closed reject (authz deny, governed-write reject, invalid input,
       unknown id)
    2  usage / config / environment (including the ADR-10 dev-tier fence)
    3  retryable — the canonical store is unreachable (StoreUnavailable)

TRUST (ADR-10 dev-tier carve-out): the identity in ``.engramory/config.toml``
is client-supplied and therefore trusted ONLY under the dev tier —
``require_dev_profile`` refuses anything else. Production access is
gateway-only with OIDC-verified claims.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import inspect
import json
import logging
import os
import sys
import tomllib
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from engramory.access.authz import ActorContext
from engramory.access.poisoning_guard import MemoryPoisoningError
from engramory.access.surface import AccessSurface, AuthzError, GovernedWriteRejected
from engramory.adapters.factory import (
    DevTierFenceError,
    adapters_for_profile,
    require_dev_profile,
)
from engramory.core.kb_graph import ingest_sdd_knowledge_graph
from engramory.core.models import MEMORY_TYPES, ValidationError, thaw_mapping
from engramory.core.repository import Repository, StoreUnavailable
from engramory.workers.distillation import reflect
from engramory.workers.graph_projection import reproject_all
from engramory.workers.runner import start_daemon

CONFIG_DIRNAME = ".engramory"
CONFIG_FILENAME = "config.toml"
DEFAULT_SCOPES = ("agent", "project")


class ConfigError(RuntimeError):
    """Missing or malformed .engramory/config.toml (exit 2)."""


@dataclass(frozen=True, slots=True)
class CliConfig:
    """Parsed .engramory/config.toml — actor identity + store DSN."""

    ctx: ActorContext
    dsn: str
    path: Path


def _discover_config(start: Path | None = None) -> Path:
    current = (start or Path.cwd()).resolve()
    for candidate in (current, *current.parents):
        path = candidate / CONFIG_DIRNAME / CONFIG_FILENAME
        if path.exists():
            return path
    raise ConfigError(
        f"no {CONFIG_DIRNAME}/{CONFIG_FILENAME} found from {current} upward — "
        "run `engramory init` first"
    )


def _parse_config_text(raw_text: str, path: Path) -> CliConfig:
    try:
        raw = tomllib.loads(raw_text)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"unreadable config {path}: {exc}") from exc
    try:
        actor = raw["actor"]
        scopes = actor.get("scopes", list(DEFAULT_SCOPES))
        if not isinstance(scopes, list):  # a TOML string is iterable char-wise
            raise ConfigError(f"config {path}: actor.scopes must be a list")
        raw_domain = actor.get("domain_id")
        raw_role = actor.get("agent_role")
        raw_roles = actor.get("roles", [])
        if not isinstance(raw_roles, list):
            raise ConfigError(f"config {path}: actor.roles must be a list")
        raw_persona = actor.get("persona_instance_id")
        ctx = ActorContext(
            agent_id=actor["agent_id"],
            project_id=actor["project_id"],
            tenant_id=actor["tenant_id"],
            scopes=frozenset(scopes),
            domain_id=str(raw_domain).strip() if raw_domain else None,
            agent_role=str(raw_role).strip() if raw_role else None,
            roles=frozenset(str(r).strip().lower() for r in raw_roles if str(r).strip()),
            persona_instance_id=str(raw_persona).strip() if raw_persona else None,
        )
        dsn = raw["store"]["dsn"]
    except (KeyError, TypeError) as exc:
        raise ConfigError(f"config {path} is missing required keys: {exc}") from exc
    return CliConfig(ctx=ctx, dsn=dsn, path=path)


def _load_config(explicit: str | None = None) -> CliConfig:
    if explicit:
        path = Path(explicit)
        try:
            return _parse_config_text(path.read_text(), path)
        except OSError as exc:
            raise ConfigError(f"unreadable config {path}: {exc}") from exc

    try:
        path = _discover_config()
        return _parse_config_text(path.read_text(), path)
    except ConfigError:
        dsn = os.getenv("ENGRAMORY_DATABASE_URL") or os.getenv("DATABASE_URL")
        if dsn:
            agent_id = os.getenv("ENGRAMORY_AGENT_ID", "default-agent")
            project_id = os.getenv("ENGRAMORY_PROJECT_ID", "default-project")
            tenant_id = os.getenv("ENGRAMORY_TENANT_ID", "default")
            domain_id = os.getenv("ENGRAMORY_DOMAIN_ID") or None
            scopes_raw = os.getenv("ENGRAMORY_SCOPES")
            scopes = scopes_raw.split(",") if scopes_raw else list(DEFAULT_SCOPES)
            agent_role = os.getenv("ENGRAMORY_AGENT_ROLE") or None
            roles_raw = os.getenv("ENGRAMORY_ROLES")
            roles = (
                frozenset(r.strip().lower() for r in roles_raw.split(",") if r.strip())
                if roles_raw
                else frozenset()
            )
            persona_instance_id = os.getenv("ENGRAMORY_PERSONA_INSTANCE_ID") or None
            ctx = ActorContext(
                agent_id=agent_id,
                project_id=project_id,
                tenant_id=tenant_id,
                scopes=frozenset(scopes),
                domain_id=domain_id,
                agent_role=agent_role,
                roles=roles,
                persona_instance_id=persona_instance_id,
            )
            return CliConfig(ctx=ctx, dsn=dsn, path=Path(".env"))
        raise


def _emit(as_json: bool, payload: dict[str, Any], human: str) -> None:
    print(json.dumps(payload, ensure_ascii=False) if as_json else human)


# ── commands ────────────────────────────────────────────────────────────────


def _upsert_profile_best_effort(
    agent_id: str,
    dsn: str,
    tenant_id: str = "default",
    domain_id: str | None = None,
) -> str:
    """L3 profile row: init still succeeds when the store is down — the row
    lands on a later init run (every init retries, including re-runs on an
    existing config) without clobbering existing profile metadata."""
    from engramory.core.models import AgentProfile

    async def _do_upsert() -> None:
        repo = Repository(dsn)
        try:
            existing = await repo.get_agent_profile(agent_id, tenant_id=tenant_id)
            prefs: dict[str, Any] = (
                thaw_mapping(existing.standing_preferences) if existing is not None else {}
            )
            if domain_id and not prefs.get("department_focus"):
                prefs["department_focus"] = domain_id
            display = (
                existing.display_name
                if (existing is not None and existing.display_name)
                else agent_id
            )
            await repo.upsert_agent_profile(
                AgentProfile(
                    agent_id=agent_id,
                    display_name=display,
                    standing_preferences=prefs,
                    tenant_id=tenant_id,
                )
            )
        finally:
            if hasattr(repo, "close"):
                await repo.close()

    try:
        asyncio.run(_do_upsert())
    except StoreUnavailable as exc:
        print(f"engramory init: store unreachable, profile deferred: {exc}", file=sys.stderr)
        return "deferred"
    return "created"


def _cmd_init(args: argparse.Namespace) -> int:
    cfg_path = Path(CONFIG_DIRNAME) / CONFIG_FILENAME
    domain_id = getattr(args, "domain_id", None)
    force = bool(getattr(args, "force", False))
    if cfg_path.exists() and not force:
        profile_state = _upsert_profile_best_effort(
            args.agent_id, args.dsn, args.tenant_id, domain_id=domain_id
        )
        _emit(
            args.json,
            {"created": False, "config": str(cfg_path), "profile": profile_state},
            f"exists: {cfg_path}",
        )
        return 0
    if args.scopes:
        scopes = args.scopes.split(",")
    else:
        scopes = list(DEFAULT_SCOPES)
        if domain_id and "domain" not in scopes:
            scopes.append("domain")
    cfg_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        # nosemgrep  # reason: owner-only 0o700 dir permissions needed for traversal
        os.chmod(cfg_path.parent, 0o700)
    domain_line = f"domain_id = {json.dumps(domain_id)}\n" if domain_id else ""
    cfg_path.write_text(
        "[actor]\n"
        f"agent_id = {json.dumps(args.agent_id)}\n"
        f"project_id = {json.dumps(args.project_id)}\n"
        f"tenant_id = {json.dumps(args.tenant_id)}\n"
        f"{domain_line}"
        f"scopes = {json.dumps(scopes)}\n"
        "\n[store]\n"
        f"dsn = {json.dumps(args.dsn)}\n"
    )
    with contextlib.suppress(OSError):
        os.chmod(cfg_path, 0o600)
    # The config carries a DSN (credentials): keep the whole directory out of git.
    gitignore = Path(".gitignore")
    entry = f"{CONFIG_DIRNAME}/"
    existing = gitignore.read_text() if gitignore.exists() else ""
    existing_lines = {ln.strip() for ln in existing.splitlines()}
    if entry not in existing_lines and CONFIG_DIRNAME not in existing_lines:
        gitignore.write_text(existing.rstrip("\n") + ("\n" if existing else "") + entry + "\n")
    profile_state = _upsert_profile_best_effort(
        args.agent_id, args.dsn, args.tenant_id, domain_id=domain_id
    )
    _emit(
        args.json,
        {"created": True, "config": str(cfg_path), "profile": profile_state},
        f"created: {cfg_path}",
    )
    return 0


async def _close_adapters(adapters: Any, *, repo: Repository | None = None) -> None:
    targets: list[Any] = [
        getattr(adapters, attr, None)
        for attr in ("cache", "llm", "vector", "graph", "events", "storage")
    ]
    if repo is not None:
        targets.append(repo)
    for adapter in targets:
        if adapter is None:
            continue
        closer = getattr(adapter, "close", None) or getattr(adapter, "aclose", None)
        if closer is not None:
            try:
                res = closer()
                if inspect.isawaitable(res):
                    await res
            except Exception as exc:  # noqa: BLE001  # reason: adapter cleanup must never mask command outcome
                logging.getLogger(__name__).debug("Adapter close error ignored: %s", exc)


def _run_with_surface(
    args: argparse.Namespace,
    op: Callable[[AccessSurface, ActorContext], Coroutine[Any, Any, dict[str, Any]]],
    human: Callable[[dict[str, Any]], str],
) -> int:
    config = _load_config(getattr(args, "config", None))
    adapters = adapters_for_profile(dsn=config.dsn)
    repo = Repository(config.dsn)
    surface = AccessSurface(
        repo,
        graph=adapters.graph,
        llm=getattr(adapters, "llm", None),
        storage=getattr(adapters, "storage", None),
        cache=getattr(adapters, "cache", None),
        events=getattr(adapters, "events", None),
        vector=getattr(adapters, "vector", None),
    )

    async def _runner() -> dict[str, Any]:
        try:
            return await op(surface, config.ctx)
        finally:
            res_aclose = surface._close_telemetry()
            if inspect.isawaitable(res_aclose):
                await res_aclose
            await _close_adapters(adapters, repo=repo)

    payload = asyncio.run(_runner())
    _emit(args.json, payload, human(payload))
    return 0


def _cmd_memory_add(args: argparse.Namespace) -> int:
    async def op(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
        extra_add_kwargs: dict[str, Any] = {}
        if getattr(args, "scope", "agent") != "agent":
            extra_add_kwargs["scope"] = args.scope
        if getattr(args, "domain_id", None):
            extra_add_kwargs["domain_id"] = args.domain_id
        if getattr(args, "specialization", None):
            extra_add_kwargs["specializations"] = list(args.specialization)
        if getattr(args, "brain_variant", None):
            extra_add_kwargs["brain_variant"] = args.brain_variant
        if getattr(args, "type_hint", None):
            extra_add_kwargs["type_hint"] = args.type_hint
        if getattr(args, "session_id", None):
            extra_add_kwargs["session_id"] = args.session_id
        episode_id = await surface.memory_add(
            ctx, content=args.content, kind=args.kind, **extra_add_kwargs
        )
        return {"episode_id": episode_id}

    return _run_with_surface(args, op, lambda p: f"episode {p['episode_id']}")


def _cmd_memory_recent(args: argparse.Namespace) -> int:
    async def op(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
        episodes = await surface.memory_recent_episodes(
            ctx,
            scope=getattr(args, "scope", "agent"),
            session_id=getattr(args, "session_id", None),
            domain_id=getattr(args, "domain_id", None),
            brain_variant=getattr(args, "brain_variant", None),
            specialization=getattr(args, "specialization", None),
            limit=int(getattr(args, "limit", 20)),
        )
        return {"episodes": episodes}

    def human(payload: dict[str, Any]) -> str:
        eps = payload["episodes"]
        if not eps:
            return "no recent episodes"
        return "\n".join(
            f"{e['episode_id']}  [{e.get('kind', 'note')}]  {e['content']}" for e in eps
        )

    return _run_with_surface(args, op, human)


def _cmd_memory_search(args: argparse.Namespace) -> int:
    async def op(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
        extra_kwargs: dict[str, Any] = {}
        if getattr(args, "expand_graph", False):
            extra_kwargs["expand_graph"] = True
        if getattr(args, "include_knowledge", False):
            extra_kwargs["include_knowledge"] = True
        if getattr(args, "no_recent_l1", False):
            extra_kwargs["include_recent_l1"] = False
        if getattr(args, "domain_id", None):
            extra_kwargs["domain_id"] = args.domain_id
        if getattr(args, "brain_variant", None):
            extra_kwargs["brain_variant"] = args.brain_variant
        if getattr(args, "specialization", None):
            extra_kwargs["specialization"] = args.specialization
        if getattr(args, "memory_type", None):
            extra_kwargs["memory_types"] = list(args.memory_type)
        hits = await surface.memory_search(
            ctx, args.query, scope=args.scope, k=args.k, **extra_kwargs
        )
        return {
            "hits": [
                {
                    "memory_id": h.memory_id,
                    "summary": h.summary,
                    "score": h.score,
                    "memory_type": getattr(h, "memory_type", "episodic"),
                    "relevance_score": getattr(h, "relevance_score", h.score),
                    "confidence": getattr(h, "confidence", 0.5),
                    "retrieval_id": h.retrieval_id,
                    "token_count": h.token_count,
                    **(
                        {"provenance": thaw_mapping(h.provenance)}
                        if (
                            getattr(args, "include_knowledge", False)
                            or getattr(args, "expand_graph", False)
                        )
                        else {}
                    ),
                }
                for h in hits
            ]
        }

    def human(payload: dict[str, Any]) -> str:
        hits = payload["hits"]
        if not hits:
            return "no hits"
        return "\n".join(
            f"{h['memory_id']}  [{h.get('memory_type', 'episodic')}]  {h['summary']}" for h in hits
        )

    return _run_with_surface(args, op, human)


def _cmd_memory_feedback(args: argparse.Namespace) -> int:
    async def op(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
        await surface.memory_feedback(ctx, args.retrieval_id, args.outcome)
        return {"ok": True}

    return _run_with_surface(args, op, lambda p: "recorded")


def _cmd_memory_forget(args: argparse.Namespace) -> int:
    async def op(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
        forget_kwargs: dict[str, Any] = {}
        if getattr(args, "superseded_by", None):
            forget_kwargs["superseded_by"] = args.superseded_by
        await surface.memory_forget(ctx, args.memory_id, reason=args.reason, **forget_kwargs)
        return {"ok": True}

    return _run_with_surface(args, op, lambda p: "retired")


def _cmd_memory_supersede(args: argparse.Namespace) -> int:
    async def op(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
        sup_kwargs: dict[str, Any] = {}
        if getattr(args, "type", None):
            sup_kwargs["type"] = args.type
        if getattr(args, "scope", None):
            sup_kwargs["scope"] = args.scope
        if getattr(args, "confidence", None) is not None:
            sup_kwargs["confidence"] = args.confidence
        if getattr(args, "brain_variant", None):
            sup_kwargs["brain_variant"] = args.brain_variant
        if getattr(args, "specialization", None):
            sup_kwargs["specializations"] = list(args.specialization)
        return await surface.memory_supersede(
            ctx,
            old_memory_id=args.old_memory_id,
            summary=args.summary,
            reason=args.reason,
            **sup_kwargs,
        )

    return _run_with_surface(
        args,
        op,
        lambda p: f"superseded {p['old_memory_id']} -> {p['new_memory_id']}",
    )


def _cmd_memory_promote(args: argparse.Namespace) -> int:
    async def op(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
        extra: dict[str, Any] = {}
        verdict_sha = getattr(args, "judge_verdict_sha256", None)
        if verdict_sha is not None:
            extra["judge_verdict_sha256"] = verdict_sha
        approver_type = getattr(args, "approver_type", None)
        if approver_type is not None:
            extra["approver_type"] = approver_type
        return await surface.memory_promote(
            ctx,
            memory_id=args.memory_id,
            target_scope=args.target_scope,
            evidence_ref=args.evidence_ref,
            target_domain_id=getattr(args, "domain_id", None),
            target_project_id=getattr(args, "project_id", None),
            specializations=list(getattr(args, "specialization", None) or []) or None,
            **extra,
        )

    return _run_with_surface(
        args,
        op,
        lambda p: (
            f"promoted {p['source_memory_id']} -> {p['promoted_memory_id']} ({p['target_scope']})"
        ),
    )


def _cmd_memory_distill(args: argparse.Namespace) -> int:
    """Dev-tier ops command (not a SPEC-01 tool): run the interim reflect pass."""
    config = _load_config(getattr(args, "config", None))
    repo = Repository(config.dsn)
    adapters = adapters_for_profile(dsn=config.dsn)
    rag_params: dict[str, Any] | None = None
    if getattr(args, "rag_params_json", None):
        rag_params = json.loads(args.rag_params_json)

    async def _run_distill() -> int:
        try:
            return await reflect(
                repo,
                tenant_id=config.ctx.tenant_id,
                agent_id=config.ctx.agent_id,
                llm=adapters.llm,
                vector=adapters.vector,
                brain_variant=getattr(args, "brain_variant", None),
                distiller_model=getattr(args, "distiller_model", None),
                rag_params=rag_params,
            )
        finally:
            await _close_adapters(adapters, repo=repo)

    created = asyncio.run(_run_distill())
    out_payload: dict[str, Any] = {"created": created}
    if getattr(args, "brain_variant", None):
        out_payload["brain_variant"] = args.brain_variant
    _emit(args.json, out_payload, f"distilled {created} memorie(s)")
    return 0


def _cmd_knowledge_ingest(args: argparse.Namespace) -> int:
    if getattr(args, "text", None) is not None:

        async def op(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
            section_id = await surface.knowledge_ingest(
                ctx,
                doc_id=args.doc_id or "local",
                citation=args.citation or "§content",
                text=args.text,
                evidence_ref=args.evidence_ref,
                scope=args.scope,
                version=args.version,
            )
            return {"id": section_id, "doc_id": args.doc_id, "citation": args.citation}

        return _run_with_surface(
            args, op, lambda p: f"ingested section {p['id']} ({p['doc_id']} {p['citation']})"
        )

    if not getattr(args, "path", None):
        sys.stderr.write("knowledge ingest requires a path or --text\n")
        return 2

    target_path = Path(args.path)
    if not target_path.exists():
        sys.stderr.write(f"Path does not exist: {target_path}\n")
        return 2

    files_to_ingest: list[Path] = []
    if target_path.is_file():
        files_to_ingest.append(target_path)
    elif target_path.is_dir():
        glob_pat = "**/*" if getattr(args, "recursive", False) else "*"
        for f in sorted(target_path.glob(glob_pat)):
            if f.is_file() and not f.name.startswith("."):
                files_to_ingest.append(f)

    if not files_to_ingest:
        _emit(args.json, {"files": 0, "sections": 0}, "No files found to ingest")
        return 0

    async def op_files(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
        results = await surface.knowledge_ingest_files(
            ctx,
            paths=files_to_ingest,
            evidence_ref=getattr(args, "evidence_ref", None),
            scope=getattr(args, "scope", "project"),
            domain_id=getattr(args, "domain_id", None),
            project_graph=True,
            docling=bool(getattr(args, "docling", False)),
            repo_root=target_path if target_path.is_dir() else None,
        )
        total_sections = sum(len(ids) for ids in results.values())
        return {
            "files": len(results),
            "sections": total_sections,
            "details": results,
        }

    return _run_with_surface(
        args,
        op_files,
        lambda p: f"ingested {p['files']} file(s), {p['sections']} section(s)",
    )


def _cmd_knowledge_sync_git(args: argparse.Namespace) -> int:
    repo_path = Path(getattr(args, "repo_path", "."))
    base_sha = getattr(args, "base_sha", None)
    head_sha = getattr(args, "head_sha", None)
    sync_status: dict[str, bool] = {"success": True}

    async def op(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
        payload = await surface.knowledge_sync_git(
            ctx,
            repo_path=repo_path,
            base_sha=base_sha,
            head_sha=head_sha,
            scope=getattr(args, "scope", "project"),
        )
        sync_status["success"] = bool(payload.get("success", True))
        return payload

    rc = _run_with_surface(
        args,
        op,
        lambda payload: (
            f"git sync {'success' if payload['success'] else 'failed'}: "
            f"{payload['sections_created']} sections, {payload['files_added']} added, "
            f"{payload['files_modified']} modified, {payload['files_skipped']} skipped "
            f"({payload['duration_ms']}ms)"
        ),
    )
    if rc != 0:
        return rc
    return 0 if sync_status["success"] else 1


def _cmd_knowledge_search(args: argparse.Namespace) -> int:
    modality = getattr(args, "modality", None)
    expand_graph = bool(getattr(args, "expand_graph", False))
    graph_depth = int(getattr(args, "graph_depth", 1))

    async def op(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
        sections = await surface.knowledge_search(
            ctx,
            args.query,
            domain_id=getattr(args, "domain_id", None),
            scope=getattr(args, "scope", None),
            modality=modality,
            expand_graph=expand_graph,
            graph_depth=graph_depth,
            limit=getattr(args, "limit", 5),
        )
        return {
            "query": args.query,
            "count": len(sections),
            "results": [
                {
                    "id": s.id,
                    "doc_id": s.doc_id,
                    "citation": s.citation,
                    "scope": s.scope,
                    "version": s.version,
                    "modality": s.modality,
                    "blob_sha256": s.blob_sha256,
                    "blob_uri": s.blob_uri,
                    "media_metadata": thaw_mapping(s.media_metadata),
                    "text": s.text[:200] + ("..." if len(s.text) > 200 else ""),
                }
                for s in sections
            ],
        }

    return _run_with_surface(
        args,
        op,
        lambda payload: f"found {payload['count']} section(s) for query: {args.query!r}",
    )


def _cmd_knowledge_ingest_media(args: argparse.Namespace) -> int:
    async def op(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
        return await surface.knowledge_ingest_media(
            ctx,
            file_path=args.path,
            evidence_ref=args.evidence_ref,
            scope=getattr(args, "scope", "project"),
            embed=not bool(getattr(args, "no_embed", False)),
            project_graph=not bool(getattr(args, "no_graph", False)),
        )

    return _run_with_surface(
        args,
        op,
        lambda p: (
            f"ingested media {p['path']} (modality={p.get('modality')}, "
            f"sections={len(p.get('section_ids', []))}, blob={p.get('blob_uri')})"
        ),
    )


def _cmd_knowledge_blob_stat(args: argparse.Namespace) -> int:
    async def op(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
        res = await surface.blob_head(
            ctx,
            sha256=args.sha256,
            scope=getattr(args, "scope", "project"),
        )
        return {"found": res is not None, "blob": res}

    return _run_with_surface(
        args,
        op,
        lambda p: (
            f"blob {args.sha256}: status={p['blob']['status']} size={p['blob']['byte_size']} "
            f"tier={p['blob']['storage_tier']} chunks={p['blob']['chunk_count']}"
            if p["found"] and p["blob"]
            else f"blob {args.sha256}: not found"
        ),
    )


def _cmd_knowledge_blob_get(args: argparse.Namespace) -> int:
    from engramory.access.authz import TargetScope
    from engramory.core.docs_tools import resolve_confined_repo_path

    config = _load_config(getattr(args, "config", None))
    adapters = adapters_for_profile(dsn=config.dsn)
    repo = Repository(config.dsn)
    surface = AccessSurface(
        repo,
        graph=adapters.graph,
        llm=getattr(adapters, "llm", None),
        storage=getattr(adapters, "storage", None),
        cache=getattr(adapters, "cache", None),
        events=getattr(adapters, "events", None),
        vector=getattr(adapters, "vector", None),
    )
    out_path = resolve_confined_repo_path(args.out)

    async def run_download() -> dict[str, Any]:
        try:
            await surface._decide(
                config.ctx,
                "blob_get",
                TargetScope(
                    tenant_id=config.ctx.tenant_id, scope=getattr(args, "scope", "project")
                ),
            )
            if adapters.storage is None:
                raise RuntimeError("StoragePort adapter is not configured")
            out_path.parent.mkdir(parents=True, exist_ok=True)
            total_written = 0
            eff_scope = getattr(args, "scope", "project")
            eff_proj = (
                None
                if (eff_scope == "space" and "space" in config.ctx.scopes)
                else config.ctx.project_id
            )
            with out_path.open("wb") as fh:
                async for chunk in adapters.storage.get_stream(
                    key=args.sha256,
                    tenant_id=config.ctx.tenant_id,
                    project_id=eff_proj,
                ):
                    fh.write(chunk)
                    total_written += len(chunk)
            return {
                "sha256": args.sha256,
                "out": str(out_path),
                "bytes_written": total_written,
            }
        finally:
            await _close_adapters(adapters, repo=repo)

    payload = asyncio.run(run_download())
    _emit(
        args.json,
        payload,
        f"wrote {payload['bytes_written']} bytes to {payload['out']}",
    )
    return 0


def _cmd_worker_start(args: argparse.Namespace) -> int:
    config = _load_config(getattr(args, "config", None))
    adapters = adapters_for_profile(dsn=config.dsn)
    repo = Repository(config.dsn)
    tenant_id = os.getenv("ENGRAMORY_TENANT_ID")
    if not tenant_id and config.path != Path(".env"):
        tenant_id = config.ctx.tenant_id
    interval = args.interval or int(os.getenv("ENGRAMORY_REFLECT_INTERVAL_SEC", "300"))
    worker_kwargs: dict[str, Any] = {
        "llm": adapters.llm,
        "vector": adapters.vector,
        "events": adapters.events,
        "storage": getattr(adapters, "storage", None),
        "interval_sec": interval,
        "tenant_id": tenant_id,
    }
    graph_adapter = getattr(adapters, "graph", None)
    if graph_adapter is not None:
        try:
            params = inspect.signature(start_daemon).parameters
            if "graph" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                worker_kwargs["graph"] = graph_adapter
        except (TypeError, ValueError):
            pass
    if getattr(adapters, "cache", None) is not None:
        worker_kwargs["cache"] = adapters.cache
    return start_daemon(repo, **worker_kwargs)


def _cmd_profile_get(args: argparse.Namespace) -> int:
    async def op(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
        profile = await surface.agent_profile_get(ctx)
        return {
            "agent_id": profile.agent_id,
            "display_name": profile.display_name,
            "standing_preferences": thaw_mapping(profile.standing_preferences),
        }

    return _run_with_surface(args, op, lambda p: f"{p['agent_id']} ({p['display_name']})")


def _cmd_profile_set(args: argparse.Namespace) -> int:
    async def op(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
        prefs: dict[str, Any] = {}
        for item in getattr(args, "pref", None) or []:
            if "=" in item:
                k, v = item.split("=", 1)
                prefs[k.strip()] = v.strip()
        brain_cfg: dict[str, Any] = {}
        if getattr(args, "brain_variant", None):
            brain_cfg["active_brain_variant"] = args.brain_variant
        if getattr(args, "distiller_model", None):
            brain_cfg["distiller_model"] = args.distiller_model
        if getattr(args, "extraction_model", None):
            brain_cfg["extraction_model"] = args.extraction_model
        if getattr(args, "embedding_model", None):
            brain_cfg["embedding_model"] = args.embedding_model
        if getattr(args, "rag_params_json", None):
            brain_cfg["rag_params"] = json.loads(args.rag_params_json)
        specs = list(getattr(args, "specialization", None) or []) or None
        upserted = await surface.agent_profile_upsert(
            ctx,
            display_name=getattr(args, "display_name", None),
            agent_type=getattr(args, "agent_type", None),
            role=getattr(args, "role", None),
            domain_id=getattr(args, "domain_id", None),
            specializations=specs,
            brain_config=brain_cfg or None,
            standing_preferences=prefs or None,
        )
        return {
            "agent_id": upserted.agent_id,
            "display_name": upserted.display_name,
            "standing_preferences": thaw_mapping(upserted.standing_preferences),
        }

    return _run_with_surface(
        args, op, lambda p: f"updated profile {p['agent_id']} ({p['display_name']})"
    )


def _cmd_profile_list(args: argparse.Namespace) -> int:
    async def op(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
        roster = await surface.agent_roster_list(
            ctx,
            domain_id=getattr(args, "domain_id", None),
            agent_type=getattr(args, "agent_type", None),
            role=getattr(args, "role", None),
            specialization=getattr(args, "specialization", None),
            include_stats=not getattr(args, "no_stats", False),
        )
        return {"agents": roster, "count": len(roster)}

    def human(payload: dict[str, Any]) -> str:
        agents = payload["agents"]
        if not agents:
            return "no agents"
        return "\n".join(
            (
                f"{a['agent_id']}  type={a.get('agent_type') or '-'}  "
                f"domain={a.get('domain_id') or '-'}  "
                f"skills={a.get('active_skill_count', 0)}"
            )
            for a in agents
        )

    return _run_with_surface(args, op, human)


def _cmd_profile_export_brain(args: argparse.Namespace) -> int:
    async def op(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
        exp_kwargs: dict[str, Any] = {
            "domain_id": getattr(args, "domain_id", None),
            "min_confidence": float(getattr(args, "min_confidence", 0.5)),
            "redact_terms": list(getattr(args, "redact_term", None) or []),
        }
        if getattr(args, "brain_variant", None):
            exp_kwargs["brain_variant"] = args.brain_variant
        if getattr(args, "specialization", None):
            exp_kwargs["specialization"] = args.specialization
        if getattr(args, "limit", None) is not None:
            exp_kwargs["limit"] = int(args.limit)
        bundle = await surface.agent_brain_export(
            ctx,
            **exp_kwargs,
        )
        out_file = getattr(args, "out", None)
        if out_file:
            out_path = Path(out_file)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(bundle, indent=2), encoding="utf-8")
        return bundle

    return _run_with_surface(
        args,
        op,
        lambda p: f"exported {p['skills_exported']} portable skill(s) for {p['agent_id']}",
    )


def _cmd_profile_import_brain(args: argparse.Namespace) -> int:
    bundle_path = Path(args.file)
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))

    async def op(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
        imp_kwargs: dict[str, Any] = {
            "passport": bundle,
            "evidence_ref": args.evidence_ref,
            "target_domain_id": getattr(args, "domain_id", None),
        }
        if getattr(args, "brain_variant", None):
            imp_kwargs["brain_variant"] = args.brain_variant
        if getattr(args, "redact_term", None):
            imp_kwargs["redact_terms"] = list(args.redact_term)
        if getattr(args, "allow_type_override", False):
            imp_kwargs["allow_type_override"] = True
        return await surface.agent_brain_import(
            ctx,
            **imp_kwargs,
        )

    return _run_with_surface(
        args,
        op,
        lambda p: (
            f"imported {p['skills_imported']} portable skill(s) into "
            f"{p['tenant_id']}/{p['agent_id']}"
        ),
    )


def _cmd_profile_compare_brains(args: argparse.Namespace) -> int:
    async def op(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
        return await surface.agent_brain_compare(
            ctx,
            variant_a=args.variant_a,
            variant_b=args.variant_b,
            query=getattr(args, "query", None),
            k=int(getattr(args, "k", 5)),
            scope=getattr(args, "scope", "agent"),
            domain_id=getattr(args, "domain_id", None),
            specialization=getattr(args, "specialization", None),
        )

    return _run_with_surface(
        args,
        op,
        lambda p: (
            f"winner={p['winner']} "
            f"({p['variant_a']['brain_variant']} vs {p['variant_b']['brain_variant']})"
        ),
    )


def _cmd_profile_offboard(args: argparse.Namespace) -> int:
    async def op(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
        return await surface.agent_space_offboard(
            ctx,
            evidence_ref=args.evidence_ref,
            reason=getattr(args, "reason", "cross_tenant_reassignment"),
            purge_episodes=not getattr(args, "keep_episodes", False),
            retire_memories=not getattr(args, "keep_memories", False),
        )

    return _run_with_surface(
        args,
        op,
        lambda p: (
            f"offboarded {p['tenant_id']}/{p['agent_id']} "
            f"(retired={p['retired_memories']}, purged_episodes={p['purged_episodes']})"
        ),
    )


def _cmd_graph_reproject(args: argparse.Namespace) -> int:
    """Rebuild all graph projections from PostgreSQL into Neo4j (ADR-01/03/05)."""
    config = _load_config(getattr(args, "config", None))
    adapters = adapters_for_profile(dsn=config.dsn)
    if not adapters.graph:
        _emit(
            args.json,
            {"error": "no graph adapter configured"},
            "error: no graph adapter configured",
        )
        return 1

    repo = Repository(config.dsn)
    tenant_id = args.tenant_id or config.ctx.tenant_id

    async def run_reproject() -> dict[str, Any]:
        try:
            if adapters.graph is None:
                raise RuntimeError("Graph adapter is required for reproject")
            nodes, edges = await reproject_all(repo, adapters.graph, tenant_id=tenant_id)
            return {"status": "ok", "tenant_id": tenant_id, "nodes": nodes, "edges": edges}
        finally:
            await _close_adapters(adapters, repo=repo)

    payload = asyncio.run(run_reproject())
    msg = (
        f"reprojected graph for tenant '{tenant_id}': "
        f"{payload['nodes']} node(s), {payload['edges']} edge(s)"
    )
    _emit(args.json, payload, msg)
    return 0


def _cmd_sdd_ingest(args: argparse.Namespace) -> int:
    """Ingest SDD multi-layer corpus into PostgreSQL and project to Neo4j via AccessSurface."""
    sdd_root = Path(args.sdd_root)
    reconcile = not getattr(args, "no_reconcile", False)

    async def op(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
        req_tenant = getattr(args, "tenant_id", None)
        if req_tenant and req_tenant != ctx.tenant_id:
            await surface.audit_denial(ctx, "sdd_ingest", f"cross_tenant_denied: {req_tenant}")
            raise AuthzError("out_of_scope: cross-tenant sdd_ingest denied")
        return await surface.sdd_ingest(
            ctx,
            sdd_root=sdd_root,
            evidence_ref=getattr(args, "evidence_ref", None),
            project_id=getattr(args, "project_id", None),
            scope=getattr(args, "scope", "project"),
            reconcile=reconcile,
        )

    return _run_with_surface(
        args,
        op,
        lambda payload: (
            f"ingested SDD corpus from '{payload['sdd_root']}': "
            f"{payload['entities_ingested']} entities, {payload['relations_ingested']} relations "
            f"(project '{payload['project_id']}', tenant '{payload['tenant_id']}')"
        ),
    )


def _cmd_sdd_slice(args: argparse.Namespace) -> int:
    """Compute deterministic upstream ancestor closure for an IPLAN task."""
    scope = getattr(args, "scope", "project")
    raw_layers = getattr(args, "layers", None)
    layers = [x.strip() for x in raw_layers.split(",") if x.strip()] if raw_layers else None
    max_tokens = getattr(args, "max_tokens", 2000)
    as_markdown = getattr(args, "markdown", False)
    as_digest = getattr(args, "digest", False)
    offline = getattr(args, "offline", False)
    root_arg = getattr(args, "root", None)

    def format_slice(p: dict[str, Any]) -> str:
        if as_digest and "digest" in p:
            return str(p["digest"])
        ancestors = p["ancestors"]
        if as_markdown:
            from engramory.mcp.server import format_context_slice_markdown

            return format_context_slice_markdown(p["task_id"], ancestors)
        if not ancestors:
            return f"no upstream ancestors found for task {p['task_id']}"
        lines = [f"Context slice for {p['task_id']} ({len(ancestors)} upstream contracts):"]
        for a in ancestors:
            labels = ",".join(a.get("labels", []))
            title = a.get("properties", {}).get("name", "")
            lines.append(f"  - [{labels}] {a.get('id')}: {title}")
        return "\n".join(lines)

    if offline or root_arg is not None or as_digest:
        from engramory.core.context_tools import slice_local_context
        from engramory.core.docs_tools import resolve_confined_repo_path

        target_root = resolve_confined_repo_path(root_arg or ".")
        out_fmt = "digest" if as_digest else ("markdown" if as_markdown else "json")
        res = slice_local_context(
            target_root,
            task_id=args.task,
            depth=args.depth,
            layers=layers,
            max_tokens=max_tokens,
            output_format=out_fmt,
        )
        _emit(args.json, res, format_slice(res))
        return 0

    try:

        async def op(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
            ancestors = await surface.context_slice(
                ctx,
                task_id=args.task,
                depth=args.depth,
                scope=scope,
                layers=layers,
                max_tokens=max_tokens,
            )
            if not ancestors:
                from engramory.core.context_tools import slice_local_context
                from engramory.core.docs_tools import resolve_confined_repo_path

                target_root = resolve_confined_repo_path(".")
                local_res = slice_local_context(
                    target_root,
                    task_id=args.task,
                    depth=args.depth,
                    layers=layers,
                    max_tokens=max_tokens,
                    output_format="markdown" if as_markdown else "json",
                )
                if local_res["ancestors"]:
                    return local_res
            return {
                "task_id": args.task,
                "depth": args.depth,
                "ancestor_count": len(ancestors),
                "ancestors": list(ancestors),
            }

        return _run_with_surface(args, op, format_slice)
    except (ConfigError, StoreUnavailable):
        from engramory.core.context_tools import slice_local_context
        from engramory.core.docs_tools import resolve_confined_repo_path

        target_root = resolve_confined_repo_path(".")
        res = slice_local_context(
            target_root,
            task_id=args.task,
            depth=args.depth,
            layers=layers,
            max_tokens=max_tokens,
            output_format="markdown" if as_markdown else "json",
        )
        _emit(args.json, res, format_slice(res))
        return 0


def _cmd_sdd_blast_radius(args: argparse.Namespace) -> int:
    """Compute downstream descendant impact of modifying a document."""
    scope = getattr(args, "scope", "project")
    offline = getattr(args, "offline", False)
    root_arg = getattr(args, "root", None)

    def format_blast(p: dict[str, Any]) -> str:
        descendants = p["descendants"]
        if not descendants:
            return f"no downstream dependents found for document {p['doc_id']}"
        lines = [
            f"Blast radius for {p['doc_id']} ({len(descendants)} impacted downstream artifacts):"
        ]
        for d in descendants:
            labels = ",".join(d.get("labels", []))
            title = d.get("properties", {}).get("name", "")
            lines.append(f"  - [{labels}] {d.get('id')}: {title}")
        return "\n".join(lines)

    if offline or root_arg is not None:
        from engramory.core.context_tools import local_blast_radius
        from engramory.core.docs_tools import resolve_confined_repo_path

        target_root = resolve_confined_repo_path(root_arg or ".")
        res = local_blast_radius(target_root, doc_id=args.doc, depth=args.depth)
        _emit(args.json, res, format_blast(res))
        return 0

    try:

        async def op(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
            descendants = await surface.blast_radius(
                ctx,
                doc_id=args.doc,
                depth=args.depth,
                scope=scope,
            )
            if not descendants:
                from engramory.core.context_tools import local_blast_radius
                from engramory.core.docs_tools import resolve_confined_repo_path

                target_root = resolve_confined_repo_path(".")
                local_res = local_blast_radius(target_root, doc_id=args.doc, depth=args.depth)
                if local_res["descendants"]:
                    return local_res
            return {
                "doc_id": args.doc,
                "depth": args.depth,
                "impact_count": len(descendants),
                "descendants": list(descendants),
            }

        return _run_with_surface(args, op, format_blast)
    except (ConfigError, StoreUnavailable):
        from engramory.core.context_tools import local_blast_radius
        from engramory.core.docs_tools import resolve_confined_repo_path

        target_root = resolve_confined_repo_path(".")
        res = local_blast_radius(target_root, doc_id=args.doc, depth=args.depth)
        _emit(args.json, res, format_blast(res))
        return 0


def _cmd_sdd_validate_graph(args: argparse.Namespace) -> int:
    """Validate SDD dependency graph acyclicity and semantic cardinality invariants."""
    from engramory.core.context_tools import validate_sdd_graph
    from engramory.core.docs_tools import resolve_confined_repo_path

    target = resolve_confined_repo_path(getattr(args, "root", "."))
    report = validate_sdd_graph(target, check_invariants=bool(getattr(args, "invariants", False)))
    summary = (
        f"status={report['status']} nodes={report['nodes_scanned']} "
        f"cycles={len(report['cycles'])} violations={len(report['violations'])}"
    )
    _emit(args.json, report, summary)
    return 0 if report["passed"] else 1


def _cmd_sdd_check_invariants(args: argparse.Namespace) -> int:
    """Run pre-merge contract erosion guard and optional downstream blast-radius advisories."""
    from engramory.core.context_tools import check_sdd_invariants
    from engramory.core.docs_tools import resolve_confined_repo_path

    target = resolve_confined_repo_path(getattr(args, "root", "."))
    include_warnings = not bool(getattr(args, "offline", False))
    report = check_sdd_invariants(
        target,
        base_ref=getattr(args, "base", "origin/dev"),
        chg_type=getattr(args, "type", "CODE2C"),
        include_blast_warnings=include_warnings,
    )
    summary = (
        f"status={report['status']} changed={report['changed_files_count']} "
        f"violations={len(report['violations'])} warnings={len(report['warnings'])}"
    )
    _emit(args.json, report, summary)
    return 0 if report["passed"] else 1


def _cmd_sdd_lint_policy(args: argparse.Namespace) -> int:
    """Validate repository source tree and lockfiles against .aidoc/stack-policy.yaml."""
    from engramory.core.context_tools import lint_stack_policy
    from engramory.core.docs_tools import resolve_confined_repo_path

    target = resolve_confined_repo_path(getattr(args, "root", "."))
    report = lint_stack_policy(target, policy_path=getattr(args, "policy", None))
    summary = f"status={report['status']} violations={len(report['violations'])}"
    _emit(args.json, report, summary)
    return 0 if report["passed"] else 1


def _cmd_mcp_serve(args: argparse.Namespace) -> int:
    """Run the MCP Gateway JSON-RPC server over stdio or SSE (SPEC-01 / ADR-10)."""
    from engramory.mcp.server import McpServer, is_loopback_host

    auth_env = os.environ.get("AUTHENTIK_ENABLED", "").lower() in ("1", "true", "yes")
    auth_enabled = bool(getattr(args, "auth", False) or auth_env)
    transport = getattr(args, "transport", "stdio")
    host = getattr(args, "host", "127.0.0.1")
    port = getattr(args, "port", 8000)

    if auth_enabled and transport != "sse":
        raise PermissionError(
            "MCP stdio transport cannot be used with --auth enabled (ADR-10); "
            "pass '--transport sse'"
        )
    if transport == "sse" and not auth_enabled and not is_loopback_host(host):
        raise PermissionError(
            f"Refusing to bind unauthenticated MCP SSE server to non-loopback host '{host}'; "
            "pass --auth or bind to 127.0.0.1"
        )

    config = _load_config(getattr(args, "config", None))
    adapters = adapters_for_profile(dsn=config.dsn)
    repo = Repository(config.dsn)
    surface = AccessSurface(
        repo,
        graph=adapters.graph,
        llm=getattr(adapters, "llm", None),
        storage=getattr(adapters, "storage", None),
        cache=getattr(adapters, "cache", None),
        events=getattr(adapters, "events", None),
        vector=getattr(adapters, "vector", None),
    )

    async def do_ingest(
        sdd_root: str, tenant_id: str, project_id: str, reconcile: bool = True
    ) -> tuple[int, int]:
        return await ingest_sdd_knowledge_graph(
            repo,
            adapters.graph,
            sdd_root=sdd_root,
            tenant_id=tenant_id,
            project_id=project_id,
            reconcile=reconcile,
        )

    token_validator = None
    security_gate_url = os.environ.get("SECURITY_GATE_URL")
    if auth_enabled:
        from engramory.access.jwt_auth import JWKSValidator

        jwks_url = os.environ.get(
            "AUTHENTIK_JWKS_URL",
            "https://auth.int.aiops-flow.io/application/o/engramory/jwks/",
        )
        issuer = os.environ.get(
            "AUTHENTIK_ISSUER",
            "https://auth.int.aiops-flow.io/application/o/engramory/",
        )
        audience = os.environ.get("AUTHENTIK_AUDIENCE", "engramory")
        token_validator = JWKSValidator(jwks_url, issuer=issuer, audience=audience)

    server = McpServer(
        surface,
        config.ctx,
        ingest_fn=do_ingest,
        token_validator=token_validator,
        auth_enabled=auth_enabled,
        security_gate_url=security_gate_url,
    )
    if transport == "sse":
        try:
            server.run_sse(host=host, port=port)
        finally:

            async def _close_sse() -> None:
                res_aclose = surface._close_telemetry()
                if inspect.isawaitable(res_aclose):
                    await res_aclose
                await _close_adapters(adapters, repo=repo)

            asyncio.run(_close_sse())
    else:

        async def _serve_stdio() -> None:
            try:
                await server.run_stdio()
            finally:
                res_aclose = surface._close_telemetry()
                if inspect.isawaitable(res_aclose):
                    await res_aclose
                await _close_adapters(adapters, repo=repo)

        asyncio.run(_serve_stdio())
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    """Dev-tier ops command: store reachability + tenant counts."""
    config = _load_config(getattr(args, "config", None))
    repo = Repository(config.dsn)

    async def counts() -> dict[str, Any]:
        try:
            return {
                "store": "ok",
                "episodes": await repo.count_episodes(tenant_id=config.ctx.tenant_id),
                "kb_sections": await repo.count_kb_sections(tenant_id=config.ctx.tenant_id),
                "graph_entities": await repo.count_graph_entities(tenant_id=config.ctx.tenant_id),
                "graph_relations": await repo.count_graph_relations(tenant_id=config.ctx.tenant_id),
            }
        finally:
            if hasattr(repo, "close"):
                await repo.close()

    payload = asyncio.run(counts())
    _emit(
        args.json,
        payload,
        f"store ok — {payload['episodes']} episode(s), {payload['kb_sections']} kb section(s), "
        f"{payload['graph_entities']} entity(ies), {payload['graph_relations']} relation(s)",
    )
    return 0


# ── parser + entry point ────────────────────────────────────────────────────


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="engramory",
        description="Agent memory plane — dev/CI face over AccessSurface (ADR-10).",
    )
    parser.add_argument(
        "--json", action="store_true", help="one machine-readable JSON object on stdout"
    )
    parser.add_argument(
        "--config",
        help="explicit config path "
        f"(default: {CONFIG_DIRNAME}/{CONFIG_FILENAME} discovered upward)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="scaffold .engramory/config.toml + L3 profile")
    p_init.add_argument("--agent-id", required=True)
    p_init.add_argument("--project-id", required=True)
    p_init.add_argument("--tenant-id", required=True)
    p_init.add_argument("--dsn", required=True)
    p_init.add_argument("--domain-id", default=None, help="optional department/domain focus id")
    p_init.add_argument("--scopes", help="comma-separated (default: agent,project)")
    p_init.add_argument(
        "--force", action="store_true", help="overwrite existing .engramory/config.toml"
    )
    p_init.set_defaults(func=_cmd_init)

    p_memory = sub.add_parser("memory", help="SPEC-01 memory tools")
    mem_sub = p_memory.add_subparsers(dest="memory_command", required=True)

    p_add = mem_sub.add_parser("add", help="append an episode (idempotent)")
    p_add.add_argument("--content", required=True)
    p_add.add_argument("--kind", default="note")
    p_add.add_argument(
        "--scope",
        default="agent",
        choices=["agent", "project", "domain", "space"],
        help="target memory scope (agent, project, domain, space)",
    )
    p_add.add_argument("--domain-id", default=None, help="optional department/domain focus id")
    p_add.add_argument(
        "--specialization",
        action="append",
        default=[],
        help="specialist tag for this episode (repeatable)",
    )
    p_add.add_argument("--brain-variant", default=None, help="optional brain variant tag")
    p_add.add_argument(
        "--type-hint",
        default=None,
        choices=sorted(MEMORY_TYPES),
        help="optional non-authoritative distillation type hint (episodic, semantic, procedural)",
    )
    p_add.add_argument("--session-id", default=None, help="optional session id for L1 buffer")
    p_add.set_defaults(func=_cmd_memory_add)

    p_recent = mem_sub.add_parser("recent", help="read recent unreflected L1 episodes")
    p_recent.add_argument(
        "--scope",
        default="agent",
        choices=["agent", "project", "domain", "space"],
        help="visibility scope filter",
    )
    p_recent.add_argument("--session-id", default=None, help="optional session id filter")
    p_recent.add_argument("--domain-id", default=None, help="optional domain focus filter")
    p_recent.add_argument("--brain-variant", default=None, help="optional brain variant filter")
    p_recent.add_argument("--specialization", default=None, help="optional specialist filter")
    p_recent.add_argument("--limit", type=int, default=20, help="maximum recent episodes (1..100)")
    p_recent.set_defaults(func=_cmd_memory_recent)

    p_search = mem_sub.add_parser("search", help="scoped retrieval")
    p_search.add_argument("--query", required=True)
    p_search.add_argument("--scope", default="agent")
    p_search.add_argument("--domain-id", default=None, help="optional department/domain focus id")
    p_search.add_argument("--brain-variant", default=None, help="optional brain variant filter")
    p_search.add_argument("--specialization", default=None, help="optional specialist tag filter")
    p_search.add_argument(
        "--memory-type",
        action="append",
        default=[],
        choices=sorted(MEMORY_TYPES),
        help="filter by memory type (episodic, semantic, procedural; repeatable)",
    )
    p_search.add_argument("-k", type=int, default=8)
    p_search.add_argument(
        "--include-knowledge",
        action="store_true",
        help="fuse matching L0 extracted knowledge sections alongside L2 memories",
    )
    p_search.add_argument(
        "--no-recent-l1",
        action="store_true",
        help="suppress unreflected L1 working-memory episodes from results",
    )
    p_search.add_argument(
        "--expand-graph",
        action="store_true",
        help="attach connected GraphRAG neighborhood context",
    )
    p_search.set_defaults(func=_cmd_memory_search)

    p_fb = mem_sub.add_parser("feedback", help="record a retrieval outcome")
    p_fb.add_argument("--retrieval-id", required=True)
    p_fb.add_argument("--outcome", required=True, help="useful | not_useful | harmful")
    p_fb.set_defaults(func=_cmd_memory_feedback)

    p_forget = mem_sub.add_parser("forget", help="retire a memory (soft, audited)")
    p_forget.add_argument("--memory-id", required=True)
    p_forget.add_argument("--reason", required=True)
    p_forget.add_argument(
        "--superseded-by",
        default=None,
        help="optional replacement memory_id recorded in provenance",
    )
    p_forget.set_defaults(func=_cmd_memory_forget)

    p_supersede = mem_sub.add_parser(
        "supersede", help="atomically replace a memory preserving supersedes lineage"
    )
    p_supersede.add_argument("--old-memory-id", required=True)
    p_supersede.add_argument("--summary", required=True)
    p_supersede.add_argument("--reason", required=True)
    p_supersede.add_argument("--type", default=None, choices=sorted(MEMORY_TYPES))
    p_supersede.add_argument(
        "--scope", default=None, choices=["agent", "project", "domain", "space"]
    )
    p_supersede.add_argument("--confidence", type=float, default=None)
    p_supersede.add_argument("--brain-variant", default=None)
    p_supersede.add_argument("--specialization", action="append", default=[])
    p_supersede.set_defaults(func=_cmd_memory_supersede)

    p_promote = mem_sub.add_parser(
        "promote", help="governed promotion of an L2 memory up the ADR-07 scope ladder"
    )
    p_promote.add_argument("--memory-id", required=True)
    p_promote.add_argument("--target-scope", required=True, choices=["project", "domain", "space"])
    p_promote.add_argument("--evidence-ref", required=True)
    p_promote.add_argument("--domain-id", default=None)
    p_promote.add_argument("--project-id", default=None)
    p_promote.add_argument("--specialization", action="append", default=[])
    p_promote.add_argument("--judge-verdict-sha256", default=None)
    p_promote.add_argument(
        "--approver-type", default=None, choices=["llm_judge", "human", "steward"]
    )
    p_promote.set_defaults(func=_cmd_memory_promote)

    p_distill = mem_sub.add_parser(
        "distill", help="ops: interim reflect pass (episodes -> memories)"
    )
    p_distill.add_argument("--brain-variant", default=None, help="multi-model brain variant label")
    p_distill.add_argument("--distiller-model", default=None, help="distillation model identifier")
    p_distill.add_argument("--rag-params-json", default=None, help="inline JSON RAG parameters")
    p_distill.set_defaults(func=_cmd_memory_distill)

    p_ingest_ev = mem_sub.add_parser(
        "ingest-event",
        help="ingest a canonical ExperienceEvent (deterministic UUIDv5 + OriginProvenance)",
    )
    p_ingest_ev.add_argument("--event-json", default=None, help="inline JSON ExperienceEvent")
    p_ingest_ev.add_argument("--event-file", default=None, help="path to JSON ExperienceEvent file")
    p_ingest_ev.add_argument(
        "--publish-nats",
        action="store_true",
        help="also publish the validated event to EventsPort (engramory.events.<kind>)",
    )
    p_ingest_ev.add_argument(
        "--scope",
        default="project",
        help="target scope (project|domain|space)",
    )
    p_ingest_ev.set_defaults(func=_cmd_memory_ingest_event)

    p_learn_health = mem_sub.add_parser(
        "learning-health",
        help="compute closed-loop learning calibration and repeat-findings metrics",
    )
    p_learn_health.add_argument("--project-id", default=None)
    p_learn_health.add_argument("--limit", type=int, default=500)
    p_learn_health.add_argument("--scope", default="project")
    p_learn_health.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_learn_health.set_defaults(func=_cmd_memory_learning_health)

    p_profile = sub.add_parser("profile", help="L3 identity and portable virtual employee brain")
    prof_sub = p_profile.add_subparsers(dest="profile_command", required=True)
    p_pget = prof_sub.add_parser("get", help="load the caller's own profile")
    p_pget.set_defaults(func=_cmd_profile_get)

    p_pset = prof_sub.add_parser("set", help="upsert caller's L3 Virtual Employee profile")
    p_pset.add_argument("--display-name", default=None)
    p_pset.add_argument("--agent-type", default=None, help="archetype (e.g. agent-support)")
    p_pset.add_argument("--role", default=None)
    p_pset.add_argument("--domain-id", default=None)
    p_pset.add_argument("--specialization", action="append", default=[])
    p_pset.add_argument("--brain-variant", default=None)
    p_pset.add_argument("--distiller-model", default=None)
    p_pset.add_argument("--extraction-model", default=None)
    p_pset.add_argument("--embedding-model", default=None)
    p_pset.add_argument("--rag-params-json", default=None)
    p_pset.add_argument("--pref", action="append", default=[], help="KEY=VALUE preference")
    p_pset.set_defaults(func=_cmd_profile_set)

    p_plist = prof_sub.add_parser("list", help="list and rank Virtual Employee instances in tenant")
    p_plist.add_argument("--domain-id", default=None)
    p_plist.add_argument("--agent-type", default=None)
    p_plist.add_argument("--role", default=None)
    p_plist.add_argument("--specialization", default=None)
    p_plist.add_argument("--no-stats", action="store_true")
    p_plist.set_defaults(func=_cmd_profile_list)

    p_pexport = prof_sub.add_parser(
        "export-brain",
        help="export sanitized portable L3 profile + L2 agent-scoped skills for reassignment",
    )
    p_pexport.add_argument("--domain-id", default=None, help="optional domain/department filter")
    p_pexport.add_argument("--brain-variant", default=None, help="optional brain variant filter")
    p_pexport.add_argument("--specialization", default=None, help="optional specialization filter")
    p_pexport.add_argument("--limit", type=int, default=100, help="maximum skills to export")
    p_pexport.add_argument(
        "--min-confidence", type=float, default=0.5, help="minimum L2 skill confidence"
    )
    p_pexport.add_argument(
        "--redact-term",
        action="append",
        default=[],
        help="additional tenant/customer terms to scrub (repeatable)",
    )
    p_pexport.add_argument("--out", default=None, help="optional path to write JSON bundle")
    p_pexport.set_defaults(func=_cmd_profile_export_brain)

    p_pimport = prof_sub.add_parser(
        "import-brain",
        help="import a sanitized portable virtual employee brain passport into the target tenant",
    )
    p_pimport.add_argument(
        "--file", "--in", dest="file", required=True, help="path to exported JSON brain bundle"
    )
    p_pimport.add_argument(
        "--evidence-ref", required=True, help="governed CHG/TICKET/STEWARD evidence reference"
    )
    p_pimport.add_argument(
        "--domain-id", default=None, help="optional target domain/department override"
    )
    p_pimport.add_argument(
        "--brain-variant", default=None, help="optional target brain variant override"
    )
    p_pimport.add_argument(
        "--redact-term",
        action="append",
        default=[],
        help="additional terms to scrub on import (repeatable)",
    )
    p_pimport.add_argument(
        "--allow-type-override",
        action="store_true",
        help="allow cross-archetype brain import",
    )
    p_pimport.set_defaults(func=_cmd_profile_import_brain)

    p_pcompare = prof_sub.add_parser(
        "compare-brains", help="compare two multi-model brain variants side-by-side"
    )
    p_pcompare.add_argument("--variant-a", required=True)
    p_pcompare.add_argument("--variant-b", required=True)
    p_pcompare.add_argument("--query", default=None)
    p_pcompare.add_argument("--domain-id", default=None)
    p_pcompare.add_argument("--specialization", default=None)
    p_pcompare.add_argument("--scope", default="agent")
    p_pcompare.add_argument("-k", type=int, default=5)
    p_pcompare.set_defaults(func=_cmd_profile_compare_brains)

    p_poffboard = prof_sub.add_parser(
        "offboard", help="transactionally offboard caller's private agent space on current tenant"
    )
    p_poffboard.add_argument("--evidence-ref", required=True)
    p_poffboard.add_argument("--reason", default="cross_tenant_reassignment")
    p_poffboard.add_argument("--keep-episodes", action="store_true")
    p_poffboard.add_argument("--keep-memories", action="store_true")
    p_poffboard.set_defaults(func=_cmd_profile_offboard)

    p_knowledge = sub.add_parser("knowledge", aliases=["kb"], help="L0 knowledge tools")
    kb_sub = p_knowledge.add_subparsers(dest="knowledge_command", required=True)
    p_kb_ingest = kb_sub.add_parser("ingest", help="governed knowledge section/file ingest")
    p_kb_ingest.add_argument("path", nargs="?", default=None, help="path to file or directory")
    p_kb_ingest.add_argument("--doc-id", default=None)
    p_kb_ingest.add_argument("--citation", default=None)
    p_kb_ingest.add_argument("--text", default=None)
    p_kb_ingest.add_argument("--evidence-ref", default=None)
    p_kb_ingest.add_argument("--scope", default="project")
    p_kb_ingest.add_argument("--domain-id", default=None)
    p_kb_ingest.add_argument("--version", type=int, default=1)
    p_kb_ingest.add_argument(
        "--recursive", "-r", action="store_true", help="recursively ingest directory"
    )
    p_kb_ingest.add_argument("--docling", action="store_true", help="enable Docling extraction")
    p_kb_ingest.set_defaults(func=_cmd_knowledge_ingest)

    p_kb_media = kb_sub.add_parser(
        "ingest-media", help="governed multimodal file ingest into CAS + kb_sections + graph"
    )
    p_kb_media.add_argument("path", help="path to media file (image, audio, video, pdf)")
    p_kb_media.add_argument(
        "--evidence-ref", required=True, help="approved evidence reference (ADR-06)"
    )
    p_kb_media.add_argument("--scope", default="project")
    p_kb_media.add_argument("--no-embed", action="store_true", help="skip vector embedding")
    p_kb_media.add_argument("--no-graph", action="store_true", help="skip graph projection")
    p_kb_media.set_defaults(func=_cmd_knowledge_ingest_media)

    p_kb_bstat = kb_sub.add_parser("blob-stat", help="inspect PostgreSQL CAS blob manifest")
    p_kb_bstat.add_argument("sha256", help="64-character hex SHA-256 content address")
    p_kb_bstat.add_argument("--scope", default="project")
    p_kb_bstat.set_defaults(func=_cmd_knowledge_blob_stat)

    p_kb_bget = kb_sub.add_parser("blob-get", help="stream PostgreSQL CAS blob to local file")
    p_kb_bget.add_argument("sha256", help="64-character hex SHA-256 content address")
    p_kb_bget.add_argument("--out", required=True, help="confined output file path")
    p_kb_bget.add_argument("--scope", default="project")
    p_kb_bget.set_defaults(func=_cmd_knowledge_blob_get)

    p_kb_sync = kb_sub.add_parser("sync-git", help="commit-differential incremental git sync")
    p_kb_sync.add_argument("--repo-path", default=".", help="path to git repository")
    p_kb_sync.add_argument("--base-sha", default=None, help="base commit SHA for diff")
    p_kb_sync.add_argument("--head-sha", default=None, help="head commit SHA for diff")
    p_kb_sync.add_argument("--scope", default="project")
    p_kb_sync.set_defaults(func=_cmd_knowledge_sync_git)

    p_kb_search = kb_sub.add_parser("search", help="search knowledge sections")
    p_kb_search.add_argument("query", help="query string")
    p_kb_search.add_argument("--limit", type=int, default=5, help="max results to return")
    p_kb_search.add_argument("--scope", default=None, help="filter by scope")
    p_kb_search.add_argument("--domain-id", default=None, help="filter by domain_id")
    p_kb_search.add_argument(
        "--modality",
        default=None,
        choices=["text", "markdown", "pdf", "document", "image", "audio", "video"],
        help="filter by modality",
    )
    p_kb_search.add_argument(
        "--expand-graph",
        action="store_true",
        help="attach connected GraphRAG neighborhood context",
    )
    p_kb_search.add_argument(
        "--graph-depth",
        type=int,
        default=1,
        help="GraphRAG traversal depth (1..6)",
    )
    p_kb_search.set_defaults(func=_cmd_knowledge_search)

    p_worker = sub.add_parser("worker", help="background worker daemon")
    w_sub = p_worker.add_subparsers(dest="worker_command", required=True)
    p_wstart = w_sub.add_parser("start", help="start the reflection background runner")
    p_wstart.add_argument("--interval", type=int, default=None, help="reflection interval seconds")
    p_wstart.set_defaults(func=_cmd_worker_start)

    p_graph = sub.add_parser("graph", help="L0/L1 graph tools")
    g_sub = p_graph.add_subparsers(dest="graph_command", required=True)
    p_greproject = g_sub.add_parser(
        "reproject", help="rebuild graph projections from PostgreSQL into Neo4j"
    )
    p_greproject.add_argument(
        "--tenant-id", default=None, help="target tenant (default: from config)"
    )
    p_greproject.set_defaults(func=_cmd_graph_reproject)

    p_sdd = sub.add_parser("sdd", help="SDD knowledge graph & context slicing tools")
    sdd_sub = p_sdd.add_subparsers(dest="sdd_command", required=True)

    p_sdd_ingest = sdd_sub.add_parser(
        "ingest", help="ingest multi-layer SDD corpus into Postgres and Neo4j"
    )
    p_sdd_ingest.add_argument(
        "--sdd-root", default="sdd", help="root directory of SDD layers (default: sdd)"
    )
    p_sdd_ingest.add_argument(
        "--project-id", default=None, help="target project id (default: from config)"
    )
    p_sdd_ingest.add_argument(
        "--tenant-id", default=None, help="target tenant id (default: from config)"
    )
    p_sdd_ingest.add_argument(
        "--evidence-ref",
        default=None,
        help="approved governance evidence reference (ADR-06)",
    )
    p_sdd_ingest.add_argument(
        "--scope",
        default="project",
        help="visibility scope (project, domain, space)",
    )
    p_sdd_ingest.add_argument(
        "--no-reconcile",
        action="store_true",
        help="disable automatic pruning of stale deleted/renamed entities",
    )
    p_sdd_ingest.set_defaults(func=_cmd_sdd_ingest)

    p_sdd_slice = sdd_sub.add_parser(
        "slice", help="compute deterministic upstream ancestor context slice for a task"
    )
    p_sdd_slice.add_argument("--task", required=True, help="task id (e.g. IPLAN-03)")
    p_sdd_slice.add_argument(
        "--depth", type=int, default=6, help="maximum traversal depth (default: 6)"
    )
    p_sdd_slice.add_argument(
        "--scope", default="project", help="visibility scope (default: project)"
    )
    p_sdd_slice.add_argument(
        "--layers",
        default=None,
        help="comma-separated list of SDD layers to include (e.g. SPEC,ADR,EARS)",
    )
    p_sdd_slice.add_argument(
        "--max-tokens",
        type=int,
        default=2000,
        help="maximum token budget for the slice (default: 2000)",
    )
    p_sdd_slice.add_argument(
        "--markdown",
        action="store_true",
        help="format output as structured markdown with links",
    )
    p_sdd_slice.add_argument(
        "--digest",
        action="store_true",
        help="format output as a Tier 0/1/2 token-compacted prompt digest",
    )
    p_sdd_slice.add_argument(
        "--offline",
        action="store_true",
        help="force local workspace DAG traversal without querying Postgres/Neo4j",
    )
    p_sdd_slice.add_argument(
        "--root",
        default=None,
        help="local workspace root directory for offline/hybrid DAG slicing",
    )
    p_sdd_slice.set_defaults(func=_cmd_sdd_slice)

    p_sdd_blast = sdd_sub.add_parser(
        "blast-radius", help="compute downstream blast radius impact of a document change"
    )
    p_sdd_blast.add_argument("--doc", required=True, help="document id (e.g. ADR-03 or SPEC-03)")
    p_sdd_blast.add_argument(
        "--depth", type=int, default=6, help="maximum traversal depth (default: 6)"
    )
    p_sdd_blast.add_argument(
        "--scope", default="project", help="visibility scope (default: project)"
    )
    p_sdd_blast.add_argument(
        "--offline",
        action="store_true",
        help="force local workspace DAG traversal without querying Postgres/Neo4j",
    )
    p_sdd_blast.add_argument(
        "--root",
        default=None,
        help="local workspace root directory for offline/hybrid blast radius",
    )
    p_sdd_blast.set_defaults(func=_cmd_sdd_blast_radius)

    p_sdd_val = sdd_sub.add_parser(
        "validate-graph", help="validate SDD DAG acyclicity and semantic cardinality invariants"
    )
    p_sdd_val.add_argument("--root", default=".", help="workspace root directory (default: .)")
    p_sdd_val.add_argument(
        "--invariants",
        action="store_true",
        help="enforce SDD-GRAPH v2.0 semantic cardinality and oracle trace rules",
    )
    p_sdd_val.set_defaults(func=_cmd_sdd_validate_graph)

    p_sdd_inv = sdd_sub.add_parser(
        "check-invariants", help="pre-merge contract erosion guard and blast-radius advisories"
    )
    p_sdd_inv.add_argument("--root", default=".", help="workspace root directory (default: .)")
    p_sdd_inv.add_argument("--base", default="origin/dev", help="base git reference")
    p_sdd_inv.add_argument(
        "--type", default="CODE2C", help="change classification (e.g. CODE2C, DIR2C, SEED2C)"
    )
    p_sdd_inv.add_argument(
        "--offline", action="store_true", help="skip blast-radius advisory check"
    )
    p_sdd_inv.set_defaults(func=_cmd_sdd_check_invariants)

    p_sdd_pol = sdd_sub.add_parser(
        "lint-policy", help="validate codebase and lockfiles against .aidoc/stack-policy.yaml"
    )
    p_sdd_pol.add_argument("--root", default=".", help="workspace root directory (default: .)")
    p_sdd_pol.add_argument(
        "--policy",
        default=None,
        help="path to stack-policy.yaml (default: .aidoc/stack-policy.yaml)",
    )
    p_sdd_pol.set_defaults(func=_cmd_sdd_lint_policy)

    p_mcp = sub.add_parser("mcp", help="run MCP gateway server (stdio or SSE)")
    p_mcp.add_argument(
        "--transport",
        choices=["stdio", "sse"],
        default="stdio",
        help="MCP transport protocol (default: stdio)",
    )
    p_mcp.add_argument("--host", default="127.0.0.1", help="SSE host to bind (default: 127.0.0.1)")
    p_mcp.add_argument(
        "--port", type=int, default=8000, help="SSE port to listen on (default: 8000)"
    )
    p_mcp.add_argument(
        "--auth", action="store_true", help="enable Authentik OIDC bearer token verification"
    )
    p_mcp.set_defaults(func=_cmd_mcp_serve)

    p_status = sub.add_parser("status", help="ops: store reachability + counts")
    p_status.set_defaults(func=_cmd_status)
    _register_docs_subcommands(sub)
    return parser


def _configure_windows_event_loop() -> None:
    """Select SelectorEventLoop on Windows for psycopg3 async compatibility."""
    if sys.platform == "win32" and hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def main(argv: list[str] | None = None) -> int:
    _configure_windows_event_loop()
    try:
        args = _build_parser().parse_args(argv)
    except SystemExit as exc:  # argparse: 0 for --help, 2 for usage errors
        return 0 if exc.code in (0, None) else 2
    try:
        is_daemon = args.command == "worker" or (
            args.command == "mcp"
            and (
                getattr(args, "auth", False)
                or os.environ.get("AUTHENTIK_ENABLED", "").lower() in ("1", "true", "yes")
            )
        )
        if not is_daemon:
            require_dev_profile("cli")  # ADR-10 dev-tier fence — before any identity use
        return int(args.func(args))
    except ConfigError as exc:
        print(f"engramory: {exc}", file=sys.stderr)
        return 2
    # AuthzError/GovernedWriteRejected/MemoryPoisoningError MUST
    # be matched before the fence clause or every deny would exit 2, not 1.
    except DevTierFenceError as exc:  # the ADR-10 dev-tier fence
        print(f"engramory: {exc}", file=sys.stderr)
        return 2
    except (AuthzError, GovernedWriteRejected, MemoryPoisoningError, PermissionError) as exc:
        print(f"engramory: denied: {exc}", file=sys.stderr)
        return 1
    except (ValidationError, ValueError) as exc:
        print(f"engramory: rejected: {exc}", file=sys.stderr)
        return 1
    except KeyError as exc:
        print(f"engramory: not found: {exc}", file=sys.stderr)
        return 1
    except StoreUnavailable as exc:
        print(f"engramory: store unavailable (retryable): {exc}", file=sys.stderr)
        return 3


def _register_docs_subcommands(sub: Any) -> None:
    p_docs = sub.add_parser("docs", help="AI-first documentation, runbook & drift tools")
    docs_sub = p_docs.add_subparsers(dest="docs_command", required=True)

    p_lint = docs_sub.add_parser(
        "lint", help="validate frontmatter, executable code blocks & prose"
    )
    p_lint.add_argument("path", nargs="?", default=".", help="file or directory to lint")
    p_lint.add_argument(
        "--repo-path",
        "--target",
        dest="repo_path",
        default=None,
        help="target file or repository path",
    )
    p_lint.add_argument("--strict", action="store_true", help="treat warnings as errors")
    p_lint.add_argument(
        "--require-frontmatter",
        action="store_true",
        help="require deterministic YAML frontmatter on all inspected Markdown files",
    )
    p_lint.add_argument(
        "--verify-registry",
        action="store_true",
        help="validate frontmatter endpoints and triggers structure (DOC-REG-001)",
    )
    p_lint.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="emit JSON output"
    )
    p_lint.set_defaults(func=_cmd_docs_lint)

    p_drift = docs_sub.add_parser(
        "check-drift", help="detect watched_paths git drift & TTL staleness"
    )
    p_drift.add_argument("path", nargs="?", default=".", help="repository path (default: .)")
    p_drift.add_argument(
        "--repo-path",
        "--target",
        dest="repo_path",
        default=None,
        help="repository path override",
    )
    p_drift.add_argument(
        "--base-ref",
        "--base",
        dest="base_ref",
        default="HEAD~1",
        help="git base ref (default: HEAD~1)",
    )
    p_drift.add_argument(
        "--head-ref",
        "--head",
        dest="head_ref",
        default="HEAD",
        help="git head ref (default: HEAD)",
    )
    p_drift.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="emit JSON output"
    )
    p_drift.set_defaults(func=_cmd_docs_check_drift)

    p_llms = docs_sub.add_parser(
        "export-llms", help="generate deterministic /llms.txt and /llms-full.txt"
    )
    p_llms.add_argument("path", nargs="?", default=".", help="repository path (default: .)")
    p_llms.add_argument(
        "--repo-path",
        "--target",
        dest="repo_path",
        default=None,
        help="repository path override",
    )
    p_llms.add_argument(
        "--write", action="store_true", help="write llms.txt (and llms-full.txt) to disk"
    )
    p_llms.add_argument(
        "--full", action="store_true", help="include full markdown corpus in output"
    )
    p_llms.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="emit JSON output"
    )
    p_llms.set_defaults(func=_cmd_docs_export_llms)

    p_slice = docs_sub.add_parser(
        "slice-runbook", help="slice executable runbook steps by doc_id or alert_id"
    )
    p_slice.add_argument(
        "--repo-path",
        "--target",
        dest="repo_path",
        default=None,
        help="optional local repository path for offline slicing",
    )
    p_slice.add_argument("--doc-id", default=None, help="filter by runbook document id")
    p_slice.add_argument(
        "--alert-id", default=None, help="filter by trigger alert id (e.g. ALT-DOC-004)"
    )
    p_slice.add_argument("--max-tier", choices=["green", "yellow", "red"], default=None)
    p_slice.add_argument(
        "--token-budget", type=int, default=2000, help="token budget (default: 2000)"
    )
    p_slice.add_argument("--format", choices=["json", "markdown"], default="json")
    p_slice.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="emit JSON output"
    )
    p_slice.set_defaults(func=_cmd_docs_slice_runbook)

    p_smoke = docs_sub.add_parser(
        "smoke-run", help="verify and run tier='green' read-only runbook probes"
    )
    p_smoke.add_argument(
        "path", nargs="?", default=".", help="repository or file path (default: .)"
    )
    p_smoke.add_argument(
        "--repo-path",
        "--target",
        dest="repo_path",
        default=None,
        help="repository or file path override",
    )
    p_smoke.add_argument("--doc-id", default=None, help="optional document id filter")
    p_smoke.add_argument(
        "--dry-run",
        action="store_true",
        help="validate allowlisted read-only green commands without executing",
    )
    p_smoke.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="emit JSON output"
    )
    p_smoke.set_defaults(func=_cmd_docs_smoke_run)

    p_ingest = docs_sub.add_parser(
        "ingest", help="ingest governed docs and runbook steps into Postgres"
    )
    p_ingest.add_argument(
        "path", nargs="?", default=".", help="repository or file path (default: .)"
    )
    p_ingest.add_argument(
        "--repo-path",
        "--target",
        dest="repo_path",
        default=None,
        help="repository or file path override",
    )
    p_ingest.add_argument("--project-id", default=None, help="override project id")
    p_ingest.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="emit JSON output"
    )
    p_ingest.set_defaults(func=_cmd_docs_ingest)

    for cmd_name in ("tools", "tool-inventory"):
        p_tools = docs_sub.add_parser(
            cmd_name, help="list the governed documentation tool inventory"
        )
        p_tools.add_argument(
            "--tier",
            choices=["Adopt", "Trial", "Hold"],
            default=None,
            help="filter tool inventory by governance tier",
        )
        p_tools.add_argument(
            "--json", action="store_true", default=argparse.SUPPRESS, help="emit JSON output"
        )
        p_tools.set_defaults(func=_cmd_docs_tools)

    p_portal = docs_sub.add_parser(
        "build-portal",
        help="stage governed docs/*.md into Astro Starlight portal with D14 redaction",
    )
    p_portal.add_argument("path", nargs="?", default=".", help="repository path (default: .)")
    p_portal.add_argument(
        "--repo-path",
        "--target",
        dest="repo_path",
        default=None,
        help="repository path override",
    )
    p_portal.add_argument(
        "--output-dir",
        default=None,
        help="custom output directory for staged Starlight Markdown",
    )
    p_portal.add_argument(
        "--dry-run",
        action="store_true",
        help="validate and count staged files without writing to disk",
    )
    p_portal.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="emit JSON output"
    )
    p_portal.set_defaults(func=_cmd_docs_build_portal)


def _cmd_docs_lint(args: argparse.Namespace) -> int:
    from engramory.core.docs_tools import lint_repo, resolve_confined_repo_path

    raw_path = args.repo_path or args.path
    target = resolve_confined_repo_path(raw_path)
    report = lint_repo(
        target,
        strict=bool(args.strict),
        require_frontmatter=bool(getattr(args, "require_frontmatter", False)),
        verify_registry=bool(getattr(args, "verify_registry", False)),
    )
    summary = (
        f"status={report['status']} files={report['files_checked']} errors={report['error_count']}"
    )
    _emit(bool(getattr(args, "json", False)), report, summary)
    return 0 if report["status"] == "ok" else 1


def _cmd_docs_tools(args: argparse.Namespace) -> int:
    from engramory.core.docs_tools import list_documentation_tools

    report = list_documentation_tools(tier=args.tier)
    lines = [
        f"{item['tool']} [{item['tier']}] — {item['category']} ({item['license']})"
        for item in report["tools"]
    ]
    _emit(bool(getattr(args, "json", False)), report, "\n".join(lines))
    return 0


def _cmd_docs_build_portal(args: argparse.Namespace) -> int:
    from pathlib import Path

    from engramory.core.docs_tools import resolve_confined_repo_path, stage_portal_bundle

    raw_path = args.repo_path or args.path
    target = resolve_confined_repo_path(raw_path)
    out_dir = Path(args.output_dir) if args.output_dir else None
    report = stage_portal_bundle(
        target,
        output_dir=out_dir,
        dry_run=bool(args.dry_run),
    )
    summary = (
        f"status={report['status']} files_staged={report['files_staged']} "
        f"scrubbed={report['scrubbed_files']}"
    )
    _emit(bool(getattr(args, "json", False)), report, summary)
    return 0


def _cmd_docs_check_drift(args: argparse.Namespace) -> int:
    from engramory.core.docs_tools import check_repo_drift, resolve_confined_repo_path

    raw_path = args.repo_path or args.path
    target = resolve_confined_repo_path(raw_path)
    report = check_repo_drift(target, base_ref=args.base_ref, head_ref=args.head_ref)
    _emit(
        bool(getattr(args, "json", False)),
        report,
        f"status={report['status']} findings={report['finding_count']}",
    )
    return 0 if report["status"] == "ok" else 1


def _cmd_docs_export_llms(args: argparse.Namespace) -> int:
    from engramory.core.docs_tools import export_repo_llms, resolve_confined_repo_path

    raw_path = args.repo_path or args.path
    target = resolve_confined_repo_path(raw_path)
    report = export_repo_llms(target, write_files=bool(args.write), include_full=bool(args.full))
    _emit(bool(getattr(args, "json", False)), report, str(report["llms_txt"]).rstrip())
    return 0


def _cmd_docs_slice_runbook(args: argparse.Namespace) -> int:
    from engramory.core.docs_tools import resolve_confined_repo_path, slice_local_runbooks

    def _fmt_human(p: dict[str, Any]) -> str:
        return str(p.get("markdown")) if args.format == "markdown" else f"steps={p['step_count']}"

    if args.repo_path is not None:
        target = resolve_confined_repo_path(args.repo_path)
        res = slice_local_runbooks(
            target,
            doc_id=args.doc_id,
            alert_id=args.alert_id,
            max_tier=args.max_tier,
            token_budget=int(args.token_budget),
            output_format=args.format,
        )
        _emit(bool(getattr(args, "json", False)), res, _fmt_human(res))
        return 0

    try:

        async def _op(surface: AccessSurface, actor: ActorContext) -> dict[str, Any]:
            return await surface.docs_slice_runbook(
                actor,
                doc_id=args.doc_id,
                alert_id=args.alert_id,
                max_tier=args.max_tier,
                token_budget=int(args.token_budget),
                format=args.format,
            )

        return _run_with_surface(args, _op, _fmt_human)
    except (ConfigError, StoreUnavailable):
        target = resolve_confined_repo_path(".")
        res = slice_local_runbooks(
            target,
            doc_id=args.doc_id,
            alert_id=args.alert_id,
            max_tier=args.max_tier,
            token_budget=int(args.token_budget),
            output_format=args.format,
        )
        _emit(bool(getattr(args, "json", False)), res, _fmt_human(res))
        return 0


def _cmd_docs_smoke_run(args: argparse.Namespace) -> int:
    from engramory.core.docs_tools import resolve_confined_repo_path, smoke_run_green_steps

    raw_path = args.repo_path or args.path
    target = resolve_confined_repo_path(raw_path)
    report = smoke_run_green_steps(target, doc_id=args.doc_id, dry_run=bool(args.dry_run))
    summary = f"status={report['status']} passed={report['passed']} failed={report['failed']}"
    _emit(bool(getattr(args, "json", False)), report, summary)
    return 0 if report["status"] == "ok" else 1


def _cmd_docs_ingest(args: argparse.Namespace) -> int:
    import dataclasses

    from engramory.core.chunking import chunk_markdown
    from engramory.core.docs_tools import (
        _is_sdd_doc_path,
        _is_within_root,
        parse_markdown_document,
        resolve_confined_repo_path,
    )
    from engramory.core.models import KBSection

    raw_path = args.repo_path or args.path
    target = resolve_confined_repo_path(raw_path)
    bound_root = target if target.is_dir() else target.parent
    raw_files = (
        [target]
        if target.is_file()
        else sorted((target / "docs").rglob("*.md"))
        if (target / "docs").is_dir()
        else sorted(target.glob("*.md"))
    )
    md_files = [
        f
        for f in raw_files
        if _is_within_root(f, bound_root)
        and (target.is_file() or not _is_sdd_doc_path(f, bound_root))
    ]

    async def _op(surface: AccessSurface, actor: ActorContext) -> dict[str, Any]:
        if args.project_id and args.project_id != actor.project_id and "space" not in actor.scopes:
            await surface.audit_denial(
                actor,
                "docs_ingest_runbook",
                f"cross_project_override_denied: {args.project_id}",
            )
            raise AuthzError("out_of_scope: --project-id override requires space scope")
        eff_actor = (
            dataclasses.replace(actor, project_id=args.project_id) if args.project_id else actor
        )
        trust_fm = (
            eff_actor.domain_id is not None
            or "domain" in eff_actor.scopes
            or "space" in eff_actor.scopes
        )
        docs_ingested = 0
        steps_ingested = 0
        sections_ingested = 0
        for f in md_files:
            parsed = parse_markdown_document(
                f,
                repo_root=bound_root,
                tenant_id=eff_actor.tenant_id,
                project_id=eff_actor.project_id,
                domain_id=eff_actor.domain_id,
                trust_frontmatter_domain=trust_fm,
            )
            if not parsed.has_frontmatter or parsed.kb_document is None:
                continue
            doc = parsed.kb_document
            ev_ref = doc.git_commit_sha or "local-head"
            raw_text = f.read_text(encoding="utf-8", errors="replace")
            chunks = chunk_markdown(raw_text, doc.doc_id)
            if chunks:
                kb_secs = [
                    KBSection(
                        doc_id=doc.doc_id,
                        citation=cit,
                        text=txt,
                        tenant_id=eff_actor.tenant_id,
                        project_id=eff_actor.project_id,
                        domain_id=doc.domain_id,
                        scope=doc.scope,
                        version=1,
                    )
                    for cit, txt in chunks
                ]
                await surface.knowledge_ingest_batch(
                    eff_actor,
                    sections=kb_secs,
                    evidence_ref=ev_ref,
                    scope=doc.scope,
                )
                sections_ingested += len(kb_secs)
            r = await surface.docs_ingest_runbook(
                eff_actor,
                doc=doc,
                steps=parsed.steps,
                evidence_ref=ev_ref,
                scope=doc.scope,
            )
            docs_ingested += 1
            steps_ingested += int(r.get("step_count", 0))
        return {
            "status": "ok",
            "docs_ingested": docs_ingested,
            "steps_ingested": steps_ingested,
            "sections_ingested": sections_ingested,
        }

    return _run_with_surface(
        args,
        _op,
        lambda p: (
            f"docs_ingested={p['docs_ingested']} "
            f"steps_ingested={p['steps_ingested']} "
            f"sections_ingested={p['sections_ingested']}"
        ),
    )


def _cmd_memory_ingest_event(args: argparse.Namespace) -> int:
    """Ingest a canonical ExperienceEvent via AccessSurface (and optionally publish to NATS)."""
    from engramory.core.docs_tools import has_symlink_component
    from engramory.core.experience import ExperienceEvent

    raw_str = getattr(args, "event_json", None)
    event_file = getattr(args, "event_file", None)
    if event_file:
        ev_path = Path(event_file)
        if has_symlink_component(ev_path):
            raise ValidationError(f"Symlink event file rejected: {event_file}")
        raw_str = ev_path.read_text(encoding="utf-8")
    if not isinstance(raw_str, str) or not raw_str:
        raise ValueError("memory ingest-event requires either --event-json or --event-file")
    raw_dict = json.loads(raw_str)
    if not isinstance(raw_dict, dict):
        raise ValueError("ExperienceEvent JSON must decode to a JSON object")

    config = _load_config(getattr(args, "config", None))
    adapters = adapters_for_profile(dsn=config.dsn)
    repo = Repository(config.dsn)
    surface = AccessSurface(
        repo,
        graph=adapters.graph,
        llm=getattr(adapters, "llm", None),
        storage=getattr(adapters, "storage", None),
        cache=getattr(adapters, "cache", None),
        events=getattr(adapters, "events", None),
        vector=getattr(adapters, "vector", None),
    )

    async def _run() -> dict[str, Any]:
        try:
            res = await surface.memory_ingest_event(
                config.ctx,
                raw_dict,
                scope=getattr(args, "scope", "project"),
            )
            published_topic: str | None = None
            if getattr(args, "publish_nats", False) and adapters.events is not None:
                ev_obj = ExperienceEvent.from_dict(
                    {
                        **raw_dict,
                        "tenant_id": res["tenant_id"],
                        "project": res["project"],
                        "producer": res["producer"],
                    }
                )
                published_topic = f"engramory.events.{res['kind']}"
                await adapters.events.publish(topic=published_topic, event=ev_obj.to_dict())
            return {
                "episode_id": res["episode_id"],
                "event_id": res["event_id"],
                "kind": res["kind"],
                "published_topic": published_topic,
            }
        finally:
            await _close_adapters(adapters, repo=repo)

    payload = asyncio.run(_run())
    _emit(
        args.json,
        payload,
        f"episode {payload['episode_id']} (event_id={payload['event_id']})",
    )
    return 0


def _cmd_memory_learning_health(args: argparse.Namespace) -> int:
    """Compute closed-loop learning effectiveness signals over recent episodes via AccessSurface."""

    async def op(surface: AccessSurface, ctx: ActorContext) -> dict[str, Any]:
        return await surface.memory_learning_health(
            ctx,
            project_id=getattr(args, "project_id", None) or ctx.project_id,
            limit=int(getattr(args, "limit", 500)),
            scope=getattr(args, "scope", "project"),
        )

    return _run_with_surface(
        args,
        op,
        lambda payload: (
            f"paired_plans={payload['exec_ready_calibration']['paired_plans']} "
            f"calibration_mae={payload['exec_ready_calibration']['calibration_mae']} "
            f"repeat_findings_rate={payload['repeat_findings']['repeat_findings_rate']}"
        ),
    )
