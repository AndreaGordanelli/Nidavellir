"""The scope a research decision is taken in: a campaign, or a lone arena (ADR-0021).

Research mode, hypotheses, sweeps, shelving and deduplication all ask this module
which arenas count together. Every check-then-append runs under one lock per scope,
so concurrent probes from two arenas of a campaign cannot overspend a budget.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import func, select

import campaign_membership
import projection
import research_integrity as ri
import scenarios
from access import OPERATOR_ROLES
from auth import Principal
from database import Database, _stringify
from models import Campaign, Hypothesis


@dataclass(frozen=True)
class Scope:
    arena_id: str
    campaign: dict | None

    @property
    def key(self) -> str:
        return self.campaign["campaign_id"] if self.campaign else f"arena:{self.arena_id}"

    @property
    def campaign_id(self) -> str | None:
        return self.campaign["campaign_id"] if self.campaign else None

    def labs(self) -> list[str]:
        """Event scopes whose research records count together."""
        if self.campaign is None:
            return [self.arena_id]
        return [*Database().campaign_arena_ids(self.campaign_id),
                projection.CAMPAIGN_SCOPE + self.campaign_id]


def of(arena_id: str) -> Scope:
    return Scope(arena_id, Database().campaign_of(arena_id))


def same_campaign(arena_id: str, other_id: str) -> bool:
    mine = of(arena_id).campaign_id
    return mine is not None and mine == of(other_id).campaign_id


def refused(exc: ri.ResearchRefused) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=exc.detail())


def mode(scope: Scope) -> bool:
    """The campaign's setting; for a lone arena its newest operator event."""
    if scope.campaign is not None:
        return scope.campaign["research_mode"]
    events = Database().list_events(scope.arena_id, limit=1, types=(ri.MODE_EVENT,))
    return bool(events and (events[0].get("payload") or {}).get("enabled") is True)


def lineage(scope: Scope, record: dict) -> str:
    """The name deduplication is recorded under. A campaign keeps the lineage its
    arenas used before; a lone arena uses its registered scenario, else itself."""
    if scope.campaign is not None:
        return scope.campaign["lineage"] or f"campaign:{scope.campaign_id}"
    events = Database().list_events(record["id"], limit=1, types=(ri.MODE_EVENT,))
    named = (events[0].get("payload") or {}).get("lineage") if events else None
    if named:
        return f"program:{named}"
    scenario = record.get("scenario")
    if scenario and scenario in scenarios.scenario_ids():
        return f"scenario:{scenario}"
    return f"arena:{record['id']}"


def comparable_findings(scope: Scope, lineage_name: str, session=None) -> list[dict]:
    """The findings a new report is compared with, newest first: everything the
    campaign owns, whatever lineage it was recorded under, or a lone arena's lineage."""
    db = Database()
    if scope.campaign is not None:
        return db.read_events(campaign_id=scope.campaign_id, session=session)
    return [e for e in db.read_events(types=(ri.FINDING_EVENT,), session=session)
            if ((e["payload"] or {}).get("root_cause") or {}).get("lineage") == lineage_name]


@contextmanager
def guard(arena_id: str):
    """One serialized decision on the arena's scope: yields ``(scope, session)`` and
    commits at the end. A typed refusal becomes its HTTP answer and appends nothing.
    If the arena joins a campaign while this waits, it starts again in that campaign."""
    db = Database()
    try:
        while True:
            scope = of(arena_id)
            with db.guarded(campaign_membership.lock_key(scope.key)) as session:
                if projection.campaign_id_of(session, arena_id) == scope.campaign_id:
                    yield scope, session
                    return
    except ri.ResearchRefused as exc:
        raise refused(exc) from exc


def view(row: Hypothesis, *, contract: bool = True) -> dict:
    result = {
        "id": row.key, "arena_id": row.arena_id, "status": row.status, "outcome": row.outcome,
        "note": row.note, "source": row.source, "probe_budget": row.probe_budget,
        "probes_used": row.probes_used,
        "probes_left": max(0, row.probe_budget - row.probes_used) if row.status == "open" else 0,
        "contract_digest": row.contract_digest, "registered_by": row.registered_by,
        "registered_at": _stringify(row.registered_at), "tested_by": row.tested_by,
        "tested_at": _stringify(row.tested_at)}
    if contract:
        result["contract"] = json.loads(row.contract)
    return result


def list_hypotheses(scope_key: str, *, status: str | None = None, before: int | None = None,
                    limit: int = 100) -> dict:
    """Newest first. ``next_before`` is null on the last page; nothing is cut silently."""
    query = select(Hypothesis).where(Hypothesis.scope == scope_key)
    if status:
        query = query.where(Hypothesis.status == status)
    if before:
        query = query.where(Hypothesis.id < before)
    with Database()._session() as session:
        rows = list(session.scalars(query.order_by(Hypothesis.id.desc()).limit(limit + 1)))
        return {"counts": counts(session, scope_key), "hypotheses": [view(r) for r in rows[:limit]],
                "next_before": rows[limit - 1].id if len(rows) > limit else None}


def counts(session, scope_key: str) -> dict:
    found = dict(session.execute(select(Hypothesis.status, func.count()).where(
        Hypothesis.scope == scope_key).group_by(Hypothesis.status)).all())
    return {"open": found.get("open", 0), "tested": found.get("tested", 0)}


def summary_of(scope: Scope) -> dict:
    """Research state of the scope: mode, saturation ledger and hypotheses (R4)."""
    db = Database()
    state = ri.ledger(ledger_events(scope))
    with db._session() as session:
        outcomes = dict(session.execute(select(Hypothesis.outcome, func.count()).where(
            Hypothesis.scope == scope.key, Hypothesis.outcome.is_not(None))
            .group_by(Hypothesis.outcome)).all())
        return {"research_mode": mode(scope), "campaign_id": scope.campaign_id, **state,
                "hypotheses": {**counts(session, scope.key), "outcomes": outcomes}}


def summary(arena_id: str, record: dict) -> dict:
    scope = of(arena_id)
    return {"arena_id": arena_id, "lineage": lineage(scope, record), **summary_of(scope)}


def require_known(arena_id: str, hypothesis_id: str | None) -> None:
    """RE-02: a citation that names nothing would silently leave its action unlinked."""
    if hypothesis_id is None:
        return
    with Database()._session() as session:
        if projection.find_hypothesis(session, arena_id, hypothesis_id) is None:
            raise HTTPException(status_code=404, detail={
                "code": "unknown_hypothesis",
                "message": f"hypothesis {hypothesis_id!r} is not registered here"})


def left_text(budget: dict) -> str:
    """The same budget, for an answer that is only an error message (RE-03)."""
    spent = budget.get("hypothesis")
    return "" if not spent else (f" ({spent['probes_left']} of {spent['probe_budget']} probes "
                                 f"left on {spent['id']})")


def probe_gate(principal: Principal, arena_id: str, hypothesis_id: str | None,
               action: str) -> dict:
    """R1: with research mode on, an agent's probe (exec, HTTP request or replay,
    browser visit, PoC job) must cite an open hypothesis with budget left; the probe
    is charged before it runs. Operators, and scopes with the mode off, are unaffected.
    Returns what the answer should carry: the budget left on the hypothesis (RE-03)."""
    if principal.role in OPERATOR_ROLES:
        require_known(arena_id, hypothesis_id)
        return {}
    scope = of(arena_id)
    if not mode(scope):
        return {}
    if not hypothesis_id:
        raise HTTPException(status_code=422, detail={
            "code": "hypothesis_required",
            "message": "research mode is on: cite a registered hypothesis_id "
                       "(POST /arenas/{id}/hypotheses)"})
    db = Database()
    with guard(arena_id) as (scope, session):
        ri.require_not_shelved(ledger_events(scope, session))
        row = projection.find_hypothesis(session, arena_id, hypothesis_id)
        ri.require_probe_allowed(None if row is None else view(row, contract=False), hypothesis_id)
        db.append_event(session, arena_id, ri.HYPOTHESIS_PROBE,
                        {"hypothesis_id": hypothesis_id, "action": action},
                        actor=principal.name)
        session.refresh(row)
        return {"hypothesis": {"id": hypothesis_id, "probe_budget": row.probe_budget,
                               "probes_left": max(0, row.probe_budget - row.probes_used)}}


def ledger_events(scope: Scope, session=None, types=ri.LEDGER_EVENT_TYPES) -> list[dict]:
    return Database().events_of_labs(scope.labs(), types, session=session)


def set_mode(arena_id: str, *, enabled: bool, reason: str, named: str | None,
             actor: str) -> Scope:
    """Record the operator's setting. Naming a lineage puts a lone arena into the
    campaign of that lineage, the same rule the import applies to older arenas."""
    db = Database()
    wanted = f"program:{named}" if named else None
    with guard(arena_id) as (scope, session):
        if scope.campaign is not None and wanted and scope.campaign["lineage"] != wanted:
            db.lock(session, f"lineage\x1f{wanted}")
            if scope.campaign["lineage"] or session.scalar(
                    select(Campaign.id).where(Campaign.lineage == wanted)):
                raise ri.ResearchRefused(
                    "lineage_mismatch",
                    f"this arena belongs to campaign {scope.campaign['name']!r} (lineage "
                    f"{scope.campaign['lineage'] or 'none'}), not {wanted!r}")
            db.append_event(session, projection.CAMPAIGN_SCOPE + scope.campaign_id,
                            projection.LINEAGE_EVENT, {"lineage": wanted}, actor=actor)
        db.append_event(session, arena_id, ri.MODE_EVENT,
                        {"enabled": enabled, "reason": reason, "lineage": named}, actor=actor)
        if scope.campaign is None and wanted and enabled:
            campaign_id = campaign_membership.for_lineage(session, wanted, actor=actor)
            if campaign_id is not None:
                campaign_membership.join(session, arena_id=arena_id, campaign_id=campaign_id,
                                         source="lineage", actor=actor)
    return of(arena_id)


def join(arena_id: str, campaign_id: str, *, source: str, actor: str) -> None:
    """Put a lone arena, with everything it recorded, into a campaign. Once."""
    with guard(arena_id) as (scope, session):
        if scope.campaign_id == campaign_id:
            return
        if scope.campaign is not None:
            raise ri.ResearchRefused(
                "arena_has_campaign", f"this arena already belongs to "
                f"{scope.campaign['name']!r}; an arena joins one campaign and stays in it")
        campaign_membership.join(session, arena_id=arena_id, campaign_id=campaign_id,
                                 source=source, actor=actor)
