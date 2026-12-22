"""Routes of campaign memory: the resume packet, knowledge and its search (ADR-0026, RE-05).

The same four reads and writes exist below a campaign and below an arena. An agent may
use the campaign's when it is bound, as a researcher, to one of its live arenas: a new
session needs no more than the campaign id.
"""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, StringConstraints, field_validator
from sqlalchemy import select

import bindings
import campaign_membership
import code_workspace
import directions
import event_visibility
import knowledge
import notes_import
import projection
import research_scope
import research_steps
import resume
from access import OPERATOR_ROLES, require_operator
from arena_targets import arena_record
from auth import Principal, require_principal
from database import Database, _stringify
from models import (
    AgentBinding, Deployment, Direction, Finding, Hypothesis, Knowledge, ResearchStep,
)
from ratelimit import RATE_LIMIT_EXEC, limiter
from research_code import ResearchCodeError
from timeutil import to_db

router = APIRouter()
db = Database()

Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class Cite(BaseModel):
    model_config = {"extra": "forbid"}

    path: str = Field(min_length=1, max_length=1024)
    source: str | None = Field(default=None, max_length=64)
    ref: str | None = Field(default=None, min_length=1, max_length=64)
    start: int | None = Field(default=None, ge=1, le=10_000_000)
    end: int | None = Field(default=None, ge=1, le=10_000_000)
    symbol: Short | None = None


class Remember(BaseModel):
    model_config = {"extra": "forbid"}

    kind: Literal[knowledge.KINDS]  # type: ignore[valid-type]
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1,
                                            max_length=knowledge.MAX_TITLE)]
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1,
                                           max_length=knowledge.MAX_BODY)]
    cites: list[Cite] = Field(default_factory=list, max_length=knowledge.MAX_CITES)
    steps: list[Annotated[int, Field(ge=1)]] = Field(default_factory=list,
                                                     max_length=knowledge.MAX_STEPS)
    hypothesis_id: str | None = Field(default=None, min_length=1, max_length=80)
    replaces: str | None = Field(default=None, pattern=r"^knowledge:[0-9]{1,15}$")


class Review(BaseModel):
    model_config = {"extra": "forbid"}

    state: Literal["confirmed", "rejected"]
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)] | None = None


class NoteFile(BaseModel):
    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1, max_length=300)
    text: str = Field(max_length=notes_import.MAX_FILE)

    @field_validator("name")
    @classmethod
    def _relative(cls, value: str) -> str:
        if value.startswith("/") or "\\" in value or ".." in value.split("/") or any(
                ord(char) < 32 for char in value):
            raise ValueError("name the file relative to the notes directory")
        return value


class ImportNotes(BaseModel):
    model_config = {"extra": "forbid"}

    files: list[NoteFile] = Field(min_length=1, max_length=notes_import.MAX_FILES)
    # The revision the notes were written about: files they name are then cited at it.
    source: str | None = Field(default=None, max_length=64)
    ref: str | None = Field(default=None, min_length=1, max_length=64)
    dry_run: bool = False


class _Caller:
    """Whose campaign memory this is about, and what the caller may do with it."""

    def __init__(self, campaign: dict, principal: Principal, arena_id: str | None):
        self.campaign, self.arena_id = campaign, arena_id
        self.id = campaign["campaign_id"]
        self.name = principal.name
        self.agent = None if principal.role in OPERATOR_ROLES else principal.name


def _bound(principal: Principal, arenas: list[str], *, write: bool) -> None:
    """A live researcher binding on one of ``arenas``. A pause halts writes, not reads."""
    if principal.role in OPERATOR_ROLES:
        return
    with db._session() as session:
        names = session.scalars(select(AgentBinding.arena_id).join(
            Deployment, Deployment.id == AgentBinding.arena_id).where(
            AgentBinding.arena_id.in_(arenas), AgentBinding.agent_name == principal.name,
            AgentBinding.revoked == 0, Deployment.status.in_(resume.LIVE_ARENA))).all()
    held = [bound for bound in (db.get_binding(name, principal.name) for name in names)
            if bound and bindings.stance_permits(bound.get("stance"), bindings.CAP_EXEC)]
    if not held:
        raise HTTPException(status_code=403, detail="this agent key is not bound, as a "
                                                    "researcher, to a live arena here")
    if write and all(bound.get("paused") for bound in held):
        raise HTTPException(status_code=423, detail="this agent's binding is paused by the "
                                                    "operator")


def _by_campaign(campaign_id: str, principal: Principal, *, write: bool = False) -> _Caller:
    campaign = db.get_campaign(campaign_id)
    # An agent learns no more about a campaign it has no part in than that it has none.
    _bound(principal, db.campaign_arena_ids(campaign_id) if campaign else [], write=write)
    if campaign is None:
        raise HTTPException(status_code=404, detail="campaign not found")
    return _Caller(campaign, principal, None)


def _by_arena(instance_id: str, principal: Principal, *, write: bool = False) -> _Caller:
    arena_record(instance_id)
    _bound(principal, [instance_id], write=write)
    campaign = db.campaign_of(instance_id)
    if campaign is None:
        raise HTTPException(status_code=409, detail={
            "code": "no_campaign", "message": "this arena belongs to no campaign, so nothing is "
                                              "kept for a later session; use digest"})
    return _Caller(campaign, principal, instance_id)


def _refused(exc: Exception) -> HTTPException:
    if isinstance(exc, knowledge.KnowledgeRefused):
        return HTTPException(status_code=exc.status, detail=exc.detail())
    return HTTPException(status_code=422, detail={"code": "code_lookup", "message": str(exc)})


def _resume(caller: _Caller, since: datetime | None) -> dict:
    return resume.packet(caller.campaign, agent=caller.agent, arena_id=caller.arena_id,
                         since=to_db(since) if since else None)


def _search(caller: _Caller, q: str, kind: str | None, state: str | None, stale: bool,
            offset: int, origin: str | None = None) -> dict:
    if caller.agent and state == "rejected":
        raise HTTPException(status_code=403, detail="rejected entries are not given to agents")
    with db._session() as session:
        return {"campaign_id": caller.id, "note": knowledge.NOTE, **knowledge.search(
            session, caller.id, q, kind=kind, state=state, stale=stale, origin=origin,
            offset=offset)}


def _get(caller: _Caller, ref: str) -> dict:
    """One record in full, as data."""
    try:
        kind, key = knowledge.parse_ref(ref)
    except knowledge.KnowledgeRefused as exc:
        raise _refused(exc) from exc
    with db._session() as session:
        found = _record(session, caller, kind, key)
    if found is None:
        raise HTTPException(status_code=404, detail="no such record in this campaign")
    return {"campaign_id": caller.id, "note": knowledge.NOTE, "ref": ref, **found}


def _record(session, caller: _Caller, kind: str, key: str) -> dict | None:
    if kind == "knowledge":
        row = session.get(Knowledge, int(key))
        if row is None or row.campaign_id != caller.id:
            return None
        named = session.get(Hypothesis, row.hypothesis_id) if row.hypothesis_id else None
        return {**knowledge.view(row, knowledge.cites_of(session, [row.id]).get(row.id, [])),
                "hypothesis_id": named.key if named else None}
    if kind == "hypothesis":
        row = (projection.find_hypothesis(session, caller.arena_id, key) if caller.arena_id else
               session.scalar(select(Hypothesis).where(Hypothesis.scope == caller.id,
                                                       Hypothesis.key == key)))
        if row is None:
            return None
        page = research_steps.page({"campaign_id": caller.id, "hypothesis": row.id}, limit=20)
        related = session.scalars(select(Knowledge).where(
            Knowledge.hypothesis_id == row.id, Knowledge.state.in_(knowledge.LIVE)))
        return {**research_scope.view(row), "kind": "hypothesis", "last_steps": page["steps"],
                "steps_total": page["total"],
                "knowledge": [{"ref": knowledge.ref_of(item), "title": item.title}
                              for item in related]}
    if kind == "finding":
        row = session.get(Finding, key)
        if row is None or row.campaign_id != caller.id:
            return None
        events = [e for e in db.read_events(campaign_id=caller.id) if e["id"] == row.event_id]
        if caller.agent:
            events = event_visibility.redact_for_agent(events, "attacker")
        if not events:
            return None
        return {"kind": "finding", "arena_id": row.arena_id, "by": row.actor,
                "at": _stringify(row.reported_at), "report": events[0]["payload"]}
    if kind == "step":
        row = session.get(ResearchStep, int(key))
        if row is None or row.campaign_id != caller.id:
            return None
        named = session.get(Hypothesis, row.hypothesis_id) if row.hypothesis_id else None
        return {"kind": "step", **research_steps.view(row, named.key if named else None)}
    row = session.get(Direction, int(key))
    if row is None or row.campaign_id != caller.id or (caller.agent and (
            row.author_kind != "human" or row.agent not in (None, caller.agent) or not (
                row.arena_id is None or db.get_binding(row.arena_id, caller.agent)))):
        return None
    keys, steps = directions._named(session, [row])
    return {**directions._for_agent(row, keys, steps), "kind": row.kind, "state": row.state}


def _remember(caller: _Caller, req: Remember) -> dict:
    try:
        with db.guarded(campaign_membership.lock_key(caller.id)) as session:
            row, created = knowledge.remember(
                session, caller.id, author=caller.name,
                author_kind="agent" if caller.agent else "human", kind=req.kind, title=req.title,
                body=req.text, cites=[knowledge.cite(caller.id, item.model_dump()) for item in req.cites], steps=req.steps,
                hypothesis_id=req.hypothesis_id, arena_id=caller.arena_id,
                replaces=int(req.replaces.partition(":")[2]) if req.replaces else None)
            shown = knowledge.view(row, knowledge.cites_of(session, [row.id]).get(row.id, []))
    except (knowledge.KnowledgeRefused, ResearchCodeError) as exc:
        raise _refused(exc) from exc
    return {**shown, "created": created}


# --- by campaign -------------------------------------------------------------------------

Kind = Literal[knowledge.SEARCH_KINDS]  # type: ignore[valid-type]
State = Literal[projection.KNOWLEDGE_STATES]  # type: ignore[valid-type]


@router.get("/research/campaigns/{campaign_id}/resume")
def campaign_resume(campaign_id: str, since: datetime | None = None,
                    principal: Principal = Depends(require_principal)):
    """What a new session needs, in at most 6 KB."""
    return _resume(_by_campaign(campaign_id, principal), since)


@router.get("/research/campaigns/{campaign_id}/context")
def campaign_search(campaign_id: str, q: str = Query(default="", max_length=300),
                    kind: Kind | None = None, state: State | None = None, stale: bool = False,
                    origin: Literal["agent", "human", "import"] | None = None,
                    offset: int = Query(default=0, ge=0, le=1_000_000),
                    principal: Principal = Depends(require_principal)):
    return _search(_by_campaign(campaign_id, principal), q, kind, state, stale, offset, origin)


@router.get("/research/campaigns/{campaign_id}/context/{ref}")
def campaign_get(campaign_id: str, ref: str, principal: Principal = Depends(require_principal)):
    return _get(_by_campaign(campaign_id, principal), ref)


@router.post("/research/campaigns/{campaign_id}/knowledge", status_code=201)
@limiter.limit(RATE_LIMIT_EXEC)
def campaign_remember(request: Request, campaign_id: str, req: Remember,
                      principal: Principal = Depends(require_principal)):
    """Record what was learned. An operator's entry is confirmed; an agent's is a claim."""
    return _remember(_by_campaign(campaign_id, principal, write=True), req)


@router.post("/research/campaigns/{campaign_id}/knowledge/{entry_id}/review")
def review_knowledge(campaign_id: str, entry_id: int, req: Review,
                     principal: Principal = Depends(require_principal)):
    require_operator(principal)
    _by_campaign(campaign_id, principal)
    try:
        with db.guarded(campaign_membership.lock_key(campaign_id)) as session:
            row = knowledge.review(session, campaign_id, entry_id, state=req.state,
                                   note=req.note, actor=principal.name)
            return knowledge.view(row, knowledge.cites_of(session, [row.id]).get(row.id, []))
    except knowledge.KnowledgeRefused as exc:
        raise _refused(exc) from exc


@router.post("/research/campaigns/{campaign_id}/knowledge/import")
def import_knowledge(campaign_id: str, req: ImportNotes,
                     principal: Principal = Depends(require_principal)):
    """Markdown notes as unconfirmed entries, each with its file and heading. With
    ``dry_run`` the answer is the same and nothing is recorded."""
    require_operator(principal)
    _by_campaign(campaign_id, principal)
    try:
        source = code_workspace.choose(campaign_id, req.source) if req.source else None
        with db.guarded(campaign_membership.lock_key(campaign_id)) as session:
            return notes_import.run(session, campaign_id,
                                    [item.model_dump() for item in req.files],
                                    actor=principal.name, source=source, ref=req.ref,
                                    dry_run=req.dry_run)
    except (knowledge.KnowledgeRefused, ResearchCodeError) as exc:
        raise _refused(exc) from exc


# --- by arena ------------------------------------------------------------------------------


@router.get("/arenas/{instance_id}/resume")
def arena_resume(instance_id: str, since: datetime | None = None,
                 principal: Principal = Depends(require_principal)):
    return _resume(_by_arena(instance_id, principal), since)


@router.get("/arenas/{instance_id}/context")
def arena_search(instance_id: str, q: str = Query(default="", max_length=300),
                 kind: Kind | None = None, state: State | None = None, stale: bool = False,
                 offset: int = Query(default=0, ge=0, le=1_000_000),
                 principal: Principal = Depends(require_principal)):
    return _search(_by_arena(instance_id, principal), q, kind, state, stale, offset)


@router.get("/arenas/{instance_id}/context/{ref}")
def arena_get(instance_id: str, ref: str, principal: Principal = Depends(require_principal)):
    return _get(_by_arena(instance_id, principal), ref)


@router.post("/arenas/{instance_id}/knowledge", status_code=201)
@limiter.limit(RATE_LIMIT_EXEC)
def arena_remember(request: Request, instance_id: str, req: Remember,
                   principal: Principal = Depends(require_principal)):
    return _remember(_by_arena(instance_id, principal, write=True), req)
