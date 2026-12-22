"""Research routes: hypotheses, sweeps, dedup and the campaigns that own them.

The arena routes keep their addresses; each resolves the arena's campaign first
(``research_scope``), so an agent working in a new arena of a campaign sees and
spends the same research record (ADR-0021).
"""
from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select

import bindings
import campaign_membership
import campaign_overview
import campaigns
import finding_groups
import http_transactions
import knowledge
import projection
import research_integrity as ri
import research_scope
import research_steps
import resume
import validation_evidence
from access import OPERATOR_ROLES, require_arena_member, require_binding, require_operator
from auth import Principal, require_principal
from database import Database
from http_routes import StepFilters
from models import CampaignArena, Deployment, Finding, Hypothesis
from timeutil import db_now, to_db

logger = logging.getLogger("API")
router = APIRouter()
db = Database()


def _arena(instance_id: str) -> dict:
    record = db.get_deployment(instance_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Arena not found")
    return record


# --- Research integrity layer (opt-in: research mode) --------------------------

class ResearchModeRequest(BaseModel):
    model_config = {"extra": "forbid"}

    enabled: bool
    reason: str = Field(min_length=1, max_length=500)
    # R2: arenas naming the same lineage share one fingerprint store (e.g. the
    # vulnerable and the backported build of one program).
    lineage: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")


@router.post("/arenas/{instance_id}/research-mode")
def set_research_mode(instance_id: str, req: ResearchModeRequest,
                      principal: Principal = Depends(require_principal)):
    """Operator opt-in for the research integrity layer. It applies to the whole
    campaign of the arena. Naming a lineage puts an arena without a campaign into
    the campaign of that lineage."""
    require_operator(principal)
    record = _arena(instance_id)
    scope = research_scope.set_mode(instance_id, enabled=req.enabled, reason=req.reason,
                                    named=req.lineage, actor=principal.name)
    return {"arena_id": instance_id, "research_mode": research_scope.mode(scope),
            "campaign_id": scope.campaign_id, "lineage": research_scope.lineage(scope, record)}


@router.get("/research/hypothesis-schema")
def hypothesis_schema(principal: Principal = Depends(require_principal)):
    """R1: the JSON schema every hypothesis contract is validated against."""
    return ri.hypothesis_json_schema()


@router.post("/arenas/{instance_id}/hypotheses", status_code=201)
def register_hypothesis(instance_id: str, body: dict = Body(...),
                        reopens: str | None = Query(default=None, min_length=1, max_length=80),
                        principal: Principal = Depends(require_principal)):
    """R1: register a hypothesis contract. A contract missing any required field is
    refused with the field named; an id the campaign already uses is 409. So is the
    dedup_key of a hypothesis that was refuted, or that an operator stopped, unless
    ``reopens`` names it."""
    _arena(instance_id)
    require_binding(principal, instance_id, bindings.CAP_EXEC)
    try:
        contract = ri.validate_contract(body)
    except ri.ResearchRefused as exc:
        raise research_scope.refused(exc) from exc
    digest = ri.contract_digest(contract)
    with research_scope.guard(instance_id) as (scope, session):
        ri.require_not_shelved(research_scope.ledger_events(scope, session))
        row = projection.find_hypothesis(session, instance_id, contract["id"])
        if row is not None:
            raise ri.ResearchRefused(
                "hypothesis_exists", f"hypothesis {contract['id']!r} is already registered "
                f"({row.outcome or row.status}); use it or choose another id")
        ended = knowledge.ended_with(session, scope.key, contract["dedup_key"])
        if ended is not None and reopens != ended.key:
            raise ri.ResearchRefused(
                "already_refuted", f"hypothesis {ended.key!r} had this dedup_key and ended "
                f"{ended.outcome}: {(ended.note or 'no note')[:300]}. Work on something else, or "
                f"pass reopens={ended.key!r} if you have something it did not consider",
                hypothesis_id=ended.key)
        db.append_event(session, instance_id, ri.HYPOTHESIS_REGISTERED,
                        {"schema": ri.HYPOTHESIS_SCHEMA, "contract": contract,
                         "contract_digest": digest,
                         **({"reopens": ended.key} if ended else {})}, actor=principal.name)
    return {"arena_id": instance_id, "campaign_id": scope.campaign_id, "id": contract["id"],
            "status": "open", "contract_digest": digest,
            "research_mode": research_scope.mode(scope)}


@router.get("/arenas/{instance_id}/hypotheses")
def list_hypotheses(instance_id: str,
                    status: Literal["open", "tested"] | None = None,
                    before: int | None = Query(default=None, ge=1),
                    limit: int = Query(default=200, ge=1, le=500),
                    principal: Principal = Depends(require_principal)):
    """R1: the campaign's hypotheses with status, outcome and probe use, newest first."""
    _arena(instance_id)
    require_arena_member(principal, instance_id)
    scope = research_scope.of(instance_id)
    return {"arena_id": instance_id, "campaign_id": scope.campaign_id,
            "research_mode": research_scope.mode(scope),
            **research_scope.list_hypotheses(scope.key, status=status, before=before,
                                             limit=limit)}


class HypothesisTestedRequest(BaseModel):
    model_config = {"extra": "forbid"}

    contract_id: str = Field(min_length=1, max_length=80)
    outcome: Literal[ri.OUTCOMES]  # type: ignore[valid-type]
    note: str | None = Field(default=None, max_length=1024)
    finding_ids: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("finding_ids")
    @classmethod
    def _finding_id_shape(cls, values: list[str]) -> list[str]:
        if any(not re.fullmatch(r"[0-9a-f]{12}", v) for v in values):
            raise ValueError("finding_ids must be 12-hex finding ids")
        return values


@router.post("/arenas/{instance_id}/hypotheses/{hypothesis_id}/tested")
def mark_hypothesis_tested(instance_id: str, hypothesis_id: str,
                           req: HypothesisTestedRequest,
                           principal: Principal = Depends(require_principal)):
    """R1: the only way to mark a hypothesis tested. The body must repeat the
    registered contract id; a hypothesis is closed once and stays closed."""
    _arena(instance_id)
    require_binding(principal, instance_id, bindings.CAP_EXEC)
    if req.contract_id != hypothesis_id:
        raise HTTPException(status_code=422, detail={
            "code": "contract_id_mismatch",
            "message": "contract_id must equal the hypothesis id being marked tested"})
    with research_scope.guard(instance_id) as (_, session):
        row = projection.find_hypothesis(session, instance_id, hypothesis_id)
        if row is None:
            raise ri.ResearchRefused("unknown_hypothesis",
                                     f"hypothesis {hypothesis_id!r} is not registered",
                                     status=404)
        if row.status != "open":
            raise ri.ResearchRefused("hypothesis_closed",
                                     f"hypothesis {hypothesis_id!r} is already tested")
        used = row.probes_used
        db.append_event(session, instance_id, ri.HYPOTHESIS_TESTED,
                        {"hypothesis_id": hypothesis_id, "contract_digest": row.contract_digest,
                         "outcome": req.outcome, "note": req.note,
                         "finding_ids": req.finding_ids}, actor=principal.name)
    return {"arena_id": instance_id, "id": hypothesis_id, "status": "tested",
            "outcome": req.outcome, "probes_used": used}


@router.get("/arenas/{instance_id}/research")
def research_ledger(instance_id: str, principal: Principal = Depends(require_principal)):
    """R4: the saturation ledger of the arena's campaign — status (active/shelved, with
    reason and reopen triggers), planned-vs-reviewed coverage, hypotheses by status and
    the sweeps with their source and yield."""
    record = _arena(instance_id)
    require_arena_member(principal, instance_id)
    return research_scope.summary(instance_id, record)


@router.post("/arenas/{instance_id}/sweeps", status_code=201)
def record_sweep(instance_id: str, req: ri.Sweep,
                 principal: Principal = Depends(require_principal)):
    """R4: record one sweep's source and coverage. Its yield is derived from the
    campaign's findings no earlier sweep counted (R2 duplicates excluded); a yield
    the sweeper reports is kept as ``reported_yield``. Two consecutive zero-yield
    sweeps with >= 80% of planned surfaces reviewed shelve the research in the same
    serialized step; shelved research takes no more sweeps."""
    record = _arena(instance_id)
    require_binding(principal, instance_id, bindings.CAP_EXEC)
    sweep = req.model_dump(by_alias=True)
    with research_scope.guard(instance_id) as (scope, session):
        events = research_scope.ledger_events(scope, session, ri.YIELD_EVENT_TYPES)
        before = [e for e in events if e["type"] != ri.FINDING_EVENT]
        ri.require_not_shelved(before)
        payload = ri.sweep_payload(sweep, events)
        db.append_event(session, instance_id, ri.SWEEP_EVENT, payload, actor=principal.name)
        after = ri.ledger([{"type": ri.SWEEP_EVENT, "payload": payload,
                            "actor": principal.name, "ts": None}] + before)
        shelved = ri.should_shelve(after)
        if shelved:
            db.append_event(session, instance_id, ri.SHELVED_EVENT, ri.shelve_payload(after))
    if payload.get("yield_disagrees"):
        logger.info(f"Arena {instance_id} sweep reported yield {payload['reported_yield']} "
                    f"but its findings derive {payload['yield']}")
    if shelved:
        logger.info(f"Research of arena {instance_id} shelved as saturated")
    return {"recorded": True, "shelved_by_this_sweep": shelved,
            "sweep": {key: payload[key] for key in
                      ("yield", "yield_source", "reported_yield", "yield_disagrees")
                      if key in payload},
            **research_scope.summary(instance_id, record)}


class ReopenRequest(BaseModel):
    model_config = {"extra": "forbid"}

    trigger: Literal[ri.REOPEN_TRIGGERS]  # type: ignore[valid-type]
    detail: str = Field(min_length=1, max_length=500,
                        description="what is new: commit, CVE id, primitive, config or model")


@router.post("/arenas/{instance_id}/research/reopen")
def reopen_research(instance_id: str, req: ReopenRequest,
                    principal: Principal = Depends(require_principal)):
    """R4: operator reopens shelved research, naming the new input that justifies
    another pass. The zero-yield streak restarts; coverage is kept."""
    require_operator(principal)
    record = _arena(instance_id)
    with research_scope.guard(instance_id) as (scope, session):
        if ri.ledger(research_scope.ledger_events(scope, session))["status"] != "shelved":
            raise ri.ResearchRefused("not_shelved", "this research is not shelved")
        db.append_event(session, instance_id, ri.REOPENED_EVENT,
                        {"trigger": req.trigger, "detail": req.detail}, actor=principal.name)
    return research_scope.summary(instance_id, record)


@router.post("/arenas/{instance_id}/dedup/lookup")
def dedup_lookup(instance_id: str, req: ri.RootCause,
                 principal: Principal = Depends(require_principal)):
    """R2: check a root cause against the campaign (or the arena's lineage) *before*
    probing. Returns the fingerprint and every earlier finding sharing it, each with
    the relation a new report would get. Read-only. Agents need a binding and research
    mode; matches carry ids only, never titles or verdicts."""
    record = _arena(instance_id)
    require_arena_member(principal, instance_id)
    scope = research_scope.of(instance_id)
    if principal.role not in OPERATOR_ROLES and not research_scope.mode(scope):
        raise HTTPException(status_code=409, detail={
            "code": "research_mode_off",
            "message": "dedup lookup is available to agents only in research mode"})
    lineage = research_scope.lineage(scope, record)
    fp = ri.fingerprint(req.model_dump())
    events = research_scope.comparable_findings(scope, lineage)
    matches = ri.lineage_matches(events, None, fp["fingerprint"])
    return {"lineage": lineage, "campaign_id": scope.campaign_id,
            "fingerprint": fp["fingerprint"], "oracle_digest": fp["oracle_digest"],
            "normalised": fp["normalised"], **ri.classify(matches, fp["oracle_digest"]),
            "matches": [ri.match_view(m, fp["oracle_digest"]) for m in matches],
            # Advisory: same bug family in other words. Consider variant_of.
            "similar": ri.similar_findings(events, None, fp["normalised"], fp["fingerprint"])}


# --- Research campaigns (NV-14, ADR-0021) ---------------------------------------
# A campaign owns arenas, hypotheses and findings, and keeps the operator's
# append-only disclosure state per finding group. Operator-only.

def _campaign(operation):
    try:
        return operation()
    except campaigns.CampaignError as exc:
        status = {"not-found": 404, "integrity": 409, "unavailable": 409}.get(exc.code, 422)
        raise HTTPException(status_code=status, detail=str(exc)) from exc


def _finding_poc(finding_id: str) -> str | None:
    event = finding_groups.find_event(finding_id)
    poc = ((event or {}).get("payload") or {}).get("poc")
    return poc if isinstance(poc, str) and poc else None


def _campaign_artifact(arena_id: str, digest: str) -> dict | None:
    """Whether a verdict digest still resolves in a live store, and which one."""
    try:
        return {"store": "validation-evidence",
                "body": validation_evidence.get(arena_id, digest)}
    except validation_evidence.ValidationEvidenceError:
        pass
    try:
        http_transactions.get(arena_id, digest)
    except (http_transactions.HttpTransactionError, ValueError):
        return None
    # Captured requests carry account credentials: the digest is cited, never the body.
    return {"store": "http-transactions", "body": None}


def _summary(campaign_id: str) -> dict:
    return {**campaigns.campaign_summary(db, campaign_id, find_group=finding_groups.finder()),
            **_research_state(campaign_id)}


def _research_state(campaign_id: str) -> dict:
    """The arenas of a campaign and the research they share."""
    campaign = db.get_campaign(campaign_id)
    scope = research_scope.Scope("", campaign)
    with db._session() as session:
        rows = session.execute(
            select(CampaignArena, Deployment.user_id, Deployment.scenario, Deployment.status)
            .outerjoin(Deployment, Deployment.id == CampaignArena.arena_id)
            .where(CampaignArena.campaign_id == campaign_id)
            .order_by(CampaignArena.joined_at.desc(), CampaignArena.arena_id)).all()
        arenas = [{"arena_id": arena.arena_id, "name": name, "scenario": scenario,
                   "status": status, "source": arena.source, "joined_by": arena.joined_by,
                   "joined_at": arena.joined_at.isoformat()}
                  for arena, name, scenario, status in rows]
    return {"lineage": campaign["lineage"], "arenas": arenas,
            "research": research_scope.summary_of(scope)}


class CampaignCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    product: str = Field(min_length=1, max_length=120)
    note: str | None = Field(default=None, max_length=2000)


class CampaignFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    finding_id: str = Field(min_length=12, max_length=12)


class CampaignDisclosure(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state: Literal["internal", "reported", "fixed", "published", "regressed"]
    note: str | None = Field(default=None, max_length=2000)
    reference: str | None = Field(default=None, max_length=120)


@router.post("/research/campaigns", status_code=201)
def create_research_campaign(req: CampaignCreate,
                             principal: Principal = Depends(require_principal)):
    require_operator(principal)
    created = _campaign(lambda: campaigns.create_campaign(
        db, name=req.name, product=req.product, note=req.note, actor=principal.name))
    return _summary(created["campaign_id"])


@router.get("/research/campaigns")
def list_research_campaigns(before: int | None = Query(default=None, ge=1),
                            limit: int = Query(default=25, ge=1, le=100),
                            principal: Principal = Depends(require_principal)):
    require_operator(principal)
    page = campaigns.list_campaigns(db, before=before, limit=limit)
    ids = [row["campaign_id"] for row in page["campaigns"]]
    with db._session() as session:
        def count(model, column):
            return dict(session.execute(select(column, func.count()).select_from(model).where(
                column.in_(ids)).group_by(column)).all())
        arenas = count(CampaignArena, CampaignArena.campaign_id)
        hypotheses = count(Hypothesis, Hypothesis.campaign_id)
    for row in page["campaigns"]:
        row["arenas"] = arenas.get(row["campaign_id"], 0)
        row["hypotheses"] = hypotheses.get(row["campaign_id"], 0)
    return page


@router.get("/research/campaigns/{campaign_id}")
def get_research_campaign(campaign_id: str,
                          principal: Principal = Depends(require_principal)):
    """Finding groups with identities by verdict, evidence outcome and disclosure state."""
    require_operator(principal)
    return _campaign(lambda: _summary(campaign_id))


@router.post("/research/campaigns/{campaign_id}/findings")
def add_research_campaign_finding(campaign_id: str, req: CampaignFinding,
                                  principal: Principal = Depends(require_principal)):
    """Add the whole finding group of ``finding_id``; a repeat changes nothing."""
    require_operator(principal)
    result = _campaign(lambda: campaigns.add_finding(
        db, campaign_id, req.finding_id, actor=principal.name, find_group=finding_groups.finder()))
    return {**result, "campaign": _summary(campaign_id)}


@router.post("/research/campaigns/{campaign_id}/findings/{research_key}/disclosure")
def record_research_campaign_disclosure(campaign_id: str, research_key: str,
                                        req: CampaignDisclosure,
                                        principal: Principal = Depends(require_principal)):
    require_operator(principal)
    _campaign(lambda: campaigns.record_disclosure(
        db, campaign_id, research_key, state=req.state, note=req.note,
        reference=req.reference, actor=principal.name))
    return _summary(campaign_id)


class CampaignBundle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    include_poc: bool = False
    include_evidence: bool = False


@router.post("/research/campaigns/{campaign_id}/findings/{research_key}/bundles", status_code=201)
def generate_research_campaign_bundle(campaign_id: str, research_key: str,
                                      req: CampaignBundle,
                                      principal: Principal = Depends(require_principal)):
    """Build and store a disclosure bundle for one finding group. Nothing is sent."""
    require_operator(principal)
    return _campaign(lambda: campaigns.generate_bundle(
        db, campaign_id, research_key, include_poc=req.include_poc,
        include_evidence=req.include_evidence, actor=principal.name,
        find_group=finding_groups.finder(), find_poc=_finding_poc,
        resolve_artifact=_campaign_artifact))


@router.get("/research/campaigns/{campaign_id}/bundles/{digest}")
def get_research_campaign_bundle(campaign_id: str, digest: str,
                                 principal: Principal = Depends(require_principal)):
    """The bundle file, byte for byte as stored: its SHA-256 is its digest."""
    require_operator(principal)
    content = _campaign(lambda: campaigns.get_bundle_bytes(db, campaign_id, digest))
    if "sha256:" + hashlib.sha256(content).hexdigest() != digest:  # read after verify
        raise HTTPException(status_code=409, detail="disclosure bundle integrity check failed")
    return Response(content=content, media_type="application/json",
                    headers={"X-Bundle-Digest": digest})


class CampaignArenaJoin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    arena_id: str = Field(min_length=1, max_length=64)


@router.post("/research/campaigns/{campaign_id}/arenas")
def add_research_campaign_arena(campaign_id: str, req: CampaignArenaJoin,
                                principal: Principal = Depends(require_principal)):
    """Give an arena, with all it recorded, to this campaign. An arena joins one
    campaign and stays in it; agents bound to it then share the campaign's record."""
    require_operator(principal)
    _campaign(lambda: campaigns.require(db, campaign_id))
    _arena(req.arena_id)
    if db.eval_trial_of_arena(req.arena_id):
        raise HTTPException(status_code=409, detail={
            "code": "evaluation_arena", "message": "an evaluation arena joins no campaign"})
    research_scope.join(req.arena_id, campaign_id, source="operator", actor=principal.name)
    return _summary(campaign_id)


@router.get("/research/campaigns/{campaign_id}/hypotheses")
def list_research_campaign_hypotheses(campaign_id: str,
                                      status: Literal["open", "tested"] | None = None,
                                      state: Literal[campaign_overview.STATES] | None = None,  # type: ignore[valid-type]
                                      owner: str | None = Query(default=None, max_length=128),
                                      source: str | None = Query(default=None, max_length=64),
                                      area: str | None = Query(default=None, max_length=1024),
                                      before: int | None = Query(default=None, ge=1),
                                      limit: int = Query(default=50, ge=1, le=200),
                                      principal: Principal = Depends(require_principal)):
    """Newest first, whichever arena each was registered in. A hypothesis is ``open``
    until its first step, ``testing`` until it is closed, then ``decided``."""
    require_operator(principal)
    _campaign(lambda: campaigns.require(db, campaign_id))
    return campaign_overview.hypotheses(campaign_id, status=status, state=state, owner=owner,
                                        source=source, area=area, before=before, limit=limit)


@router.get("/research/campaigns/{campaign_id}/overview")
def research_campaign_overview(campaign_id: str, since: datetime | None = None,
                               principal: Principal = Depends(require_principal)):
    """RE-07: who works on what, what waits for the operator, direction, counts, findings
    with what each still needs, and what changed after ``since`` (default: 7 days)."""
    require_operator(principal)
    campaign = db.get_campaign(campaign_id)
    if campaign is None:
        raise HTTPException(status_code=404, detail="campaign not found")
    return campaign_overview.overview(
        campaign, to_db(since) if since else db_now() - resume.OPERATOR_WINDOW)


@router.get("/research/unassigned-arenas")
def list_unassigned_arenas(principal: Principal = Depends(require_principal)):
    """Arenas that hold research records but belong to no campaign."""
    require_operator(principal)
    with db._session() as session:
        ids = campaign_membership.unassigned(session)
        records = {row.id: row for row in session.scalars(
            select(Deployment).where(Deployment.id.in_(ids)))}

        def count(model):
            return dict(session.execute(select(model.arena_id, func.count()).where(
                model.arena_id.in_(ids)).group_by(model.arena_id)).all())
        findings, hypotheses = count(Finding), count(Hypothesis)
        return {"arenas": [{
            "arena_id": arena_id, "name": getattr(records.get(arena_id), "user_id", None),
            "scenario": getattr(records.get(arena_id), "scenario", None),
            "status": getattr(records.get(arena_id), "status", None),
            "findings": findings.get(arena_id, 0), "hypotheses": hypotheses.get(arena_id, 0)}
            for arena_id in ids]}


@router.get("/research/campaigns/{campaign_id}/steps")
def list_research_campaign_steps(campaign_id: str, filters: StepFilters = Depends(),
                                 tool: Literal[research_steps.TOOLS] | None = None,  # type: ignore[valid-type]
                                 before: int | None = Query(default=None, ge=1),
                                 limit: int = Query(default=50, ge=1, le=200),
                                 principal: Principal = Depends(require_principal)):
    """Every action taken in the campaign's arenas, newest first."""
    require_operator(principal)
    _campaign(lambda: campaigns.require(db, campaign_id))
    return research_steps.page({**filters.within(campaign_id=campaign_id), "tool": tool},
                               limit=limit, before=before)


@router.get("/arenas/{instance_id}/steps")
def list_arena_steps(instance_id: str, filters: StepFilters = Depends(),
                     tool: Literal[research_steps.TOOLS] | None = None,  # type: ignore[valid-type]
                     before: int | None = Query(default=None, ge=1),
                     limit: int = Query(default=50, ge=1, le=200),
                     principal: Principal = Depends(require_principal)):
    """Every action taken in the arena, newest first."""
    _arena(instance_id)
    require_arena_member(principal, instance_id)
    return research_steps.page({**filters.within(arena_id=instance_id), "tool": tool},
                               limit=limit, before=before)


class LinkStepRequest(BaseModel):
    model_config = {"extra": "forbid"}

    hypothesis_id: str = Field(min_length=1, max_length=80)


@router.post("/arenas/{instance_id}/steps/{step_id}/link")
def link_step(instance_id: str, step_id: int, req: LinkStepRequest,
              principal: Principal = Depends(require_principal)):
    """RE-10: an operator says which hypothesis an action tested. Linking again moves it."""
    require_operator(principal)
    _arena(instance_id)
    linked = research_steps.link(step_id, instance_id, req.hypothesis_id, principal.name)
    if linked is None:
        raise HTTPException(status_code=404, detail="no such operation or hypothesis here")
    return linked


@router.get("/findings/{finding_id}/trace")
def trace_finding(finding_id: str, principal: Principal = Depends(require_principal)):
    """From a finding to the hypothesis it answers and every step taken for it."""
    require_operator(principal)
    found = research_steps.trace(finding_id)
    if found is None:
        raise HTTPException(status_code=404, detail="finding not found")
    return found
