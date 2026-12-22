"""Which campaign owns an arena's research (ADR-0021, RE-01).

Membership is one ``campaign_arena`` event in the campaign's own scope. An arena
joins at launch, by reset, by an operator, or by its recorded lineage; it joins
once and stays. :func:`import_arenas` applies the lineage rule to arenas recorded
before campaigns owned research. It only appends events, and running it again
changes nothing. :func:`prepare` runs it once per database: an arena launched later
without a campaign was left out on purpose.
"""
from __future__ import annotations

import json
import uuid

from sqlalchemy import select

import projection
import research_integrity as ri
from database import Database
from models import Campaign, CampaignArena, EvalTrial, Event, Finding, ProjectionState

ACTOR = "import"
# An arena with any of these holds research that a campaign should own.
RESEARCH_TYPES = (ri.MODE_EVENT, ri.HYPOTHESIS_REGISTERED, ri.SWEEP_EVENT, ri.FINDING_EVENT)


def lock_key(scope: str) -> str:
    """The lock every research decision of a scope is taken under."""
    return f"research\x1f{scope}"


def recorded_lineage(session, arena_id: str) -> str | None:
    """The lineage this arena's research was recorded under, or None.

    The newest research-mode event that names one decides; otherwise the scenario
    lineage its findings were deduplicated in. An ``arena:`` lineage is the arena
    alone, which is no lineage."""
    for payload in session.scalars(select(Event.payload).where(
            Event.lab_id == arena_id, Event.type == ri.MODE_EVENT).order_by(Event.id.desc())):
        named = (json.loads(payload) if payload else {}).get("lineage")
        if named:
            return f"program:{named}"
    return session.scalar(select(Finding.lineage).where(
        Finding.arena_id == arena_id, Finding.lineage.startswith("scenario:"))
        .order_by(Finding.event_id.desc()).limit(1))


def join(session, *, arena_id: str, campaign_id: str, source: str, actor: str) -> None:
    """Append the membership event. The caller checked that both exist and holds the
    arena's own scope; the campaign's is taken here, because joining renames keys."""
    Database.lock(session, lock_key(campaign_id))
    Database._append_event(
        session, projection.CAMPAIGN_SCOPE + campaign_id, actor, projection.ARENA_EVENT,
        {"campaign_id": campaign_id, "arena_id": arena_id, "source": source})


def _named_like(session, lineage: str) -> list[Campaign]:
    """Campaigns without a lineage that an operator already uses for this one: they
    hold a finding of the lineage, or carry its name."""
    name = lineage.partition(":")[2].casefold()
    candidates = []
    for campaign in session.scalars(select(Campaign).where(Campaign.lineage.is_(None))
                                    .order_by(Campaign.created_at)):
        keys = [json.loads(p).get("research_key") for p in session.scalars(select(Event.payload).where(
            Event.lab_id == projection.CAMPAIGN_SCOPE + campaign.id,
            Event.type == "campaign_finding")) if p]
        holds = bool(keys) and session.scalar(select(Finding.id).where(
            Finding.research_key.in_(keys), Finding.lineage == lineage).limit(1)) is not None
        if holds or name in (campaign.name.casefold(), campaign.product.casefold()):
            candidates.append(campaign)
    return candidates


def for_lineage(session, lineage: str, *, actor: str) -> str | None:
    """The campaign of a lineage, created if there is none. None when more than one
    existing campaign fits: that choice is the operator's."""
    Database.lock(session, f"lineage\x1f{lineage}")
    found = session.scalar(select(Campaign.id).where(Campaign.lineage == lineage))
    if found:
        return found
    candidates = _named_like(session, lineage)
    if len(candidates) > 1:
        return None
    if candidates:
        campaign_id = candidates[0].id
        Database._append_event(session, projection.CAMPAIGN_SCOPE + campaign_id, actor,
                               projection.LINEAGE_EVENT, {"lineage": lineage})
        return campaign_id
    campaign_id, name = uuid.uuid4().hex, lineage.partition(":")[2]
    Database._append_event(
        session, projection.CAMPAIGN_SCOPE + campaign_id, actor, projection.CAMPAIGN_EVENT,
        {"schema": "nidavellir/research-campaign/v1", "campaign_id": campaign_id,
         "name": name, "product": name, "note": None, "lineage": lineage})
    return campaign_id


def unassigned(session) -> list[str]:
    """Arenas with research records and no campaign, oldest research first.
    Evaluation trials are measurements, not research: they never join."""
    seen = dict.fromkeys(session.scalars(select(Event.lab_id).where(
        Event.type.in_(RESEARCH_TYPES)).order_by(Event.id)))
    joined = set(session.scalars(select(CampaignArena.arena_id)))
    joined |= set(session.scalars(select(EvalTrial.arena_id)))
    return [lab for lab in seen if lab not in joined
            and not lab.startswith(projection.CAMPAIGN_SCOPE)]


def import_arenas(session) -> dict:
    """Give every unassigned arena with a recorded lineage its campaign."""
    joined: dict[str, str] = {}
    left: list[dict] = []
    for arena_id in unassigned(session):
        lineage = recorded_lineage(session, arena_id)
        campaign_id = for_lineage(session, lineage, actor=ACTOR) if lineage else None
        if campaign_id is None:
            left.append({"arena_id": arena_id, "reason":
                         "no recorded lineage" if lineage is None
                         else f"more than one campaign fits lineage {lineage}"})
            continue
        join(session, arena_id=arena_id, campaign_id=campaign_id, source="import", actor=ACTOR)
        joined[arena_id] = campaign_id
    session.flush()
    return {"joined": joined, "unassigned": left}


def prepare(session) -> dict | None:
    """Fill the research tables if this version never did, and import once: arenas
    into campaigns, then older steps to their hypotheses. Returns what was imported."""
    import step_backfill  # noqa: PLC0415 - reads this module's result

    Database.lock(session, "projection")
    state = session.get(ProjectionState, projection.NAME)
    first = state is None
    if first or state.version != projection.VERSION:
        projection.rebuild(session)
    arenas = import_arenas(session) if first else None
    steps = step_backfill.run_once(session)
    if arenas is None and steps is None:
        return None
    return {**(arenas or {"joined": {}, "unassigned": []}), "steps": steps or {}}
