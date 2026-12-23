"""Routes of the code workspace (ADR-0025, RE-04).

An operator reads from the campaign; an agent from an arena it is bound to, which
gives it the sources of that arena's campaign and no others.
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import select

import attack_surface
import bindings
import campaign_membership
import code_workspace
import projection
import research_scope
from access import require_binding, require_operator
from arena_targets import arena_record
from auth import Principal, require_principal
from database import Database
from models import Hypothesis
from ratelimit import RATE_LIMIT_EXEC, limiter
from research_code import ResearchCodeError

router = APIRouter()
db = Database()

Ref = Annotated[str, StringConstraints(min_length=1, max_length=64)]
Path_ = Annotated[str, StringConstraints(max_length=1024)]


class SourcePin(BaseModel):
    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1, max_length=64)
    checkout: str = Field(min_length=1, max_length=64)
    ref: Ref = "HEAD"
    rule_pack: str | None = Field(default=None, max_length=32)


class _Lookup(BaseModel):
    model_config = {"extra": "forbid"}

    source: str | None = Field(default=None, max_length=64)
    hypothesis_id: str | None = Field(default=None, min_length=1, max_length=80)


class Search(_Lookup):
    query: str | None = Field(default=None, min_length=1, max_length=300)
    rule: str | None = Field(default=None, max_length=64)
    regex: bool = False
    ignore_case: bool = False
    paths: list[Path_] | None = Field(default=None, max_length=8)
    offset: int = Field(default=0, ge=0, le=1_000_000)
    ref: Ref | None = None


class Read(_Lookup):
    path: Path_ = ""
    start: int = Field(default=1, ge=1, le=10_000_000)
    lines: int = Field(default=200, ge=1, le=code_workspace.MAX_READ_LINES)
    ref: Ref | None = None


class History(_Lookup):
    path: Path_ = ""
    offset: int = Field(default=0, ge=0, le=1_000_000)
    ref: Ref | None = None


class Compare(_Lookup):
    from_ref: Ref
    to_ref: Ref | None = None
    path: Path_ = ""
    offset: int = Field(default=0, ge=0, le=10_000_000)


def _refused(exc: ResearchCodeError) -> HTTPException:
    return HTTPException(status_code=422, detail={"code": "code_lookup", "message": str(exc)})


def _run(lab_id: str, campaign_id: str, principal: Principal, op: str, req: _Lookup) -> dict:
    try:
        row = code_workspace.choose(campaign_id, req.source)
        if isinstance(req, Search):
            if (req.query is None) == (req.rule is None):
                raise ResearchCodeError("give either a query or a rule")
            answer = (code_workspace.rules(row, req.rule, paths=req.paths, offset=req.offset)
                      if req.rule else code_workspace.search(
                          row, req.query, regex=req.regex, ignore_case=req.ignore_case,
                          paths=req.paths, offset=req.offset, ref=req.ref))
        elif isinstance(req, Read):
            answer = code_workspace.read(row, req.path, start=req.start, lines=req.lines,
                                         ref=req.ref)
        elif isinstance(req, History):
            answer = code_workspace.history(row, req.path, offset=req.offset, ref=req.ref)
        else:
            answer = code_workspace.compare(row, req.from_ref, to_ref=req.to_ref, path=req.path,
                                            offset=req.offset)
    except ResearchCodeError as exc:
        raise _refused(exc) from exc
    # One writer per campaign: two reads of one file at once update the same map row.
    with db.guarded(f"code\x1f{campaign_id}") as session:
        code_workspace.record(session, lab_id, campaign_id, principal.name, op, answer,
                              req.hypothesis_id)
    return answer


def _campaign(campaign_id: str, principal: Principal) -> str:
    require_operator(principal)
    if db.get_campaign(campaign_id) is None:
        raise HTTPException(status_code=404, detail="campaign not found")
    return campaign_id


def _arena(instance_id: str, principal: Principal) -> str:
    """The campaign whose source this caller may read. A pause halts it, and only the
    stance that researches a target may read its code: the pin is the operator's grant."""
    arena_record(instance_id)
    require_binding(principal, instance_id, bindings.CAP_EXEC)
    campaign_id = research_scope.of(instance_id).campaign_id
    if campaign_id is None:
        raise HTTPException(status_code=409, detail={
            "code": "no_campaign", "message": "this arena belongs to no campaign, so no source "
                                              "is pinned for it"})
    return campaign_id


def _campaign_run(campaign_id: str, principal: Principal, op: str, req: _Lookup) -> dict:
    _campaign(campaign_id, principal)
    if req.hypothesis_id is not None:
        with db._session() as session:
            if session.scalar(select(Hypothesis.id).where(
                    Hypothesis.scope == campaign_id,
                    Hypothesis.key == req.hypothesis_id)) is None:
                raise HTTPException(status_code=404, detail="hypothesis is not registered here")
    return _run(projection.CAMPAIGN_SCOPE + campaign_id, campaign_id, principal, op, req)


def _arena_run(instance_id: str, principal: Principal, op: str, req: _Lookup) -> dict:
    campaign_id = _arena(instance_id, principal)
    research_scope.require_known(instance_id, req.hypothesis_id)
    return _run(instance_id, campaign_id, principal, op, req)


# --- the operator ---------------------------------------------------------------------


@router.get("/research/checkouts")
def list_checkouts(principal: Principal = Depends(require_principal)):
    """The checkouts the operator provisioned, and the rule packs a source can use."""
    require_operator(principal)
    return {"checkouts": code_workspace.checkouts(),
            "rule_packs": {name: list(rules) for name, rules in code_workspace.RULE_PACKS.items()}}


@router.get("/research/campaigns/{campaign_id}/sources")
def campaign_code_map(campaign_id: str, source: str | None = Query(default=None, max_length=64),
                      under: str | None = Query(default=None, max_length=1024),
                      limit: int = Query(default=14, ge=1, le=60),
                      principal: Principal = Depends(require_principal)):
    """The pinned sources, and per area of each how many files were opened."""
    _campaign(campaign_id, principal)
    try:
        return code_workspace.code_map(campaign_id, name=source, under=under, limit=limit)
    except ResearchCodeError as exc:
        raise _refused(exc) from exc


@router.get("/research/campaigns/{campaign_id}/surface")
def campaign_surface(campaign_id: str, principal: Principal = Depends(require_principal)):
    """The routes the pinned source declares, next to those that were requested."""
    _campaign(campaign_id, principal)
    return attack_surface.surface(campaign_id)


@router.post("/research/campaigns/{campaign_id}/sources", status_code=201)
def pin_source(campaign_id: str, req: SourcePin,
               principal: Principal = Depends(require_principal)):
    """Pin a commit of a checkout. Agents bound to the campaign's arenas may then read
    it. The same name again moves the pin."""
    _campaign(campaign_id, principal)
    try:
        with db.guarded(campaign_membership.lock_key(campaign_id)) as session:
            code_workspace.pin(session, campaign_id, name=req.name, checkout_name=req.checkout,
                               ref=req.ref, rule_pack=req.rule_pack, actor=principal.name)
        return code_workspace.code_map(campaign_id)
    except ResearchCodeError as exc:
        raise _refused(exc) from exc


@router.post("/research/campaigns/{campaign_id}/sources/{name}/unpin")
def unpin_source(campaign_id: str, name: str, principal: Principal = Depends(require_principal)):
    """Stop offering a source. What was read from it stays on record."""
    _campaign(campaign_id, principal)
    with db.guarded(campaign_membership.lock_key(campaign_id)) as session:
        if not code_workspace.unpin(session, campaign_id, name, principal.name):
            raise HTTPException(status_code=404, detail="no such source is pinned")
    return code_workspace.code_map(campaign_id)


@router.post("/research/campaigns/{campaign_id}/code/search")
def campaign_code_search(campaign_id: str, req: Search,
                         principal: Principal = Depends(require_principal)):
    return _campaign_run(campaign_id, principal, "search", req)


@router.post("/research/campaigns/{campaign_id}/code/read")
def campaign_code_read(campaign_id: str, req: Read,
                       principal: Principal = Depends(require_principal)):
    return _campaign_run(campaign_id, principal, "read", req)


@router.post("/research/campaigns/{campaign_id}/code/history")
def campaign_code_history(campaign_id: str, req: History,
                          principal: Principal = Depends(require_principal)):
    return _campaign_run(campaign_id, principal, "history", req)


@router.post("/research/campaigns/{campaign_id}/code/compare")
def campaign_code_compare(campaign_id: str, req: Compare,
                          principal: Principal = Depends(require_principal)):
    return _campaign_run(campaign_id, principal, "compare", req)


# --- the agent, or an operator inside an arena ------------------------------------------


@router.get("/arenas/{instance_id}/code/sources")
def arena_code_map(instance_id: str, source: str | None = Query(default=None, max_length=64),
                   under: str | None = Query(default=None, max_length=1024),
                   limit: int = Query(default=14, ge=1, le=60),
                   principal: Principal = Depends(require_principal)):
    try:
        return code_workspace.code_map(_arena(instance_id, principal), name=source, under=under,
                                       limit=limit)
    except ResearchCodeError as exc:
        raise _refused(exc) from exc


@router.post("/arenas/{instance_id}/code/search")
@limiter.limit(RATE_LIMIT_EXEC)
def arena_code_search(request: Request, instance_id: str, req: Search,
                      principal: Principal = Depends(require_principal)):
    return _arena_run(instance_id, principal, "search", req)


@router.post("/arenas/{instance_id}/code/read")
@limiter.limit(RATE_LIMIT_EXEC)
def arena_code_read(request: Request, instance_id: str, req: Read,
                    principal: Principal = Depends(require_principal)):
    return _arena_run(instance_id, principal, "read", req)


@router.post("/arenas/{instance_id}/code/history")
@limiter.limit(RATE_LIMIT_EXEC)
def arena_code_history(request: Request, instance_id: str, req: History,
                       principal: Principal = Depends(require_principal)):
    return _arena_run(instance_id, principal, "history", req)


@router.post("/arenas/{instance_id}/code/compare")
@limiter.limit(RATE_LIMIT_EXEC)
def arena_code_compare(request: Request, instance_id: str, req: Compare,
                       principal: Principal = Depends(require_principal)):
    return _arena_run(instance_id, principal, "compare", req)
