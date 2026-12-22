"""The campaign page's reading of a campaign: where it stands and what waits (RE-07).

Rules only, from the same rows as the resume packet, so that the operator and a new
agent start from one state. Nothing here is stored.
"""
from __future__ import annotations

import json
from collections import Counter
from datetime import datetime

from sqlalchemy import and_, func, or_, select

import campaigns
import finding_drafts
import knowledge
import research_scope
import research_steps
import resume
from database import Database, _stringify
from models import (
    AgentBinding, CampaignArena, CampaignSource, Deployment, Direction, Event, Hypothesis, Knowledge, KnowledgeCite, ResearchStep,
)

STATES = ("open", "testing", "decided")
MAX_CHANGES = 40
PATHS_SHOWN = 3
AFTER = {"internal": "Report it to the vendor", "reported": "Waiting for the vendor's fix",
         "fixed": "Publish it", "published": None, "regressed": "Report the regression"}


# --- hypotheses ------------------------------------------------------------------------------

_WORKED = select(ResearchStep.id).where(ResearchStep.hypothesis_id == Hypothesis.id)
_IN_CODE = and_(ResearchStep.tool == "code", ResearchStep.method != "search")


def _state(name: str):
    begun = or_(Hypothesis.probes_used > 0, _WORKED.exists())
    return {"open": and_(Hypothesis.status == "open", ~begun),
            "testing": and_(Hypothesis.status == "open", begun),
            "decided": Hypothesis.status == "tested"}[name]


def hypotheses(campaign_id: str, *, status: str | None = None, state: str | None = None,
               owner: str | None = None,
               source: str | None = None, area: str | None = None,
               before: int | None = None, limit: int = 50) -> dict:
    """Newest first, with who worked on each, its last step and the files read for it.
    ``owner`` registered it or took a step for it; ``area`` is a directory of ``source``
    that was read or cited for it."""
    mine = [Hypothesis.scope == campaign_id]
    if owner:
        mine.append(or_(Hypothesis.registered_by == owner,
                        _WORKED.where(ResearchStep.actor == owner).exists()))
    if area is not None or source is not None:
        begins = (area or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        read = _WORKED.where(_IN_CODE, ResearchStep.target.like(begins, escape="\\"))
        cited = select(KnowledgeCite.knowledge_id).join(
            Knowledge, Knowledge.id == KnowledgeCite.knowledge_id).where(
            Knowledge.hypothesis_id == Hypothesis.id,
            KnowledgeCite.path.like(begins, escape="\\"))
        if source is not None:
            read = read.where(ResearchStep.node == source)
            cited = cited.where(KnowledgeCite.source == source)
        mine.append(or_(read.exists(), cited.exists()))
    with Database()._session() as session:
        states = {name: session.scalar(select(func.count()).select_from(Hypothesis).where(
            *mine, _state(name))) for name in STATES}
        query = select(Hypothesis).where(*mine)
        if state:
            query = query.where(_state(state))
        if status:
            query = query.where(Hypothesis.status == status)
        if before:
            query = query.where(Hypothesis.id < before)
        rows = list(session.scalars(query.order_by(Hypothesis.id.desc()).limit(limit + 1)))
        shown = rows[:limit]
        return {"campaign_id": campaign_id, "states": states,  # of what the filters match
                "counts": research_scope.counts(session, campaign_id),
                "owners": _owners(session, campaign_id),
                "hypotheses": _with_work(session, shown),
                "next_before": shown[-1].id if len(rows) > limit else None}


def _owners(session, campaign_id: str) -> list[str]:
    registered = select(Hypothesis.registered_by).where(Hypothesis.scope == campaign_id)
    worked = select(ResearchStep.actor).where(ResearchStep.campaign_id == campaign_id,
                                              ResearchStep.hypothesis_id.is_not(None))
    return sorted(set(session.scalars(registered.distinct()))
                  | set(session.scalars(worked.distinct())))


def _with_work(session, rows: list[Hypothesis]) -> list[dict]:
    ids = [row.id for row in rows]
    last, files, workers = {}, {}, {}
    if ids:
        newest = select(func.max(ResearchStep.id)).where(
            ResearchStep.hypothesis_id.in_(ids)).group_by(ResearchStep.hypothesis_id)
        last = {step.hypothesis_id: step for step in session.scalars(
            select(ResearchStep).where(ResearchStep.id.in_(newest)))}
        for row_id, node, target in session.execute(select(
                ResearchStep.hypothesis_id, ResearchStep.node, ResearchStep.target).where(
                ResearchStep.hypothesis_id.in_(ids), _IN_CODE).distinct()):
            files.setdefault(row_id, set()).add(f"{node}/{target.partition(':')[0]}")
        for row_id, actor, kind in session.execute(select(
                ResearchStep.hypothesis_id, ResearchStep.actor, ResearchStep.actor_kind).where(
                ResearchStep.hypothesis_id.in_(ids)).distinct()):
            workers.setdefault(row_id, {})[actor] = kind
    result = []
    for row in rows:
        step, paths = last.get(row.id), sorted(files.get(row.id, ()))
        result.append({
            **research_scope.view(row),
            "state": "decided" if row.status == "tested" else
                     "testing" if step or row.probes_used else "open",
            "workers": [{"name": name, "kind": kind}
                        for name, kind in sorted(workers.get(row.id, {}).items())],
            "last_step": research_steps.view(step, row.key) if step else None,
            "files": paths[:PATHS_SHOWN], "more_files": max(0, len(paths) - PATHS_SHOWN)})
    return result


# --- the page ----------------------------------------------------------------------------------


def _arenas(session, campaign_id: str) -> tuple[list[dict], list[dict]]:
    """Live arenas with the agents bound to them and the last thing each did; and the
    others with the day they ended."""
    rows = session.execute(select(CampaignArena, Deployment).outerjoin(
        Deployment, Deployment.id == CampaignArena.arena_id).where(
        CampaignArena.campaign_id == campaign_id)
        .order_by(CampaignArena.joined_at.desc())).all()
    live = [record for _, record in rows if record and record.status in resume.LIVE_ARENA]
    ids = [record.id for record in live]
    newest = select(func.max(ResearchStep.id)).where(ResearchStep.arena_id.in_(ids)).group_by(
        ResearchStep.arena_id, ResearchStep.actor)
    steps = {(step.arena_id, step.actor): research_steps.view(step, key)
             for step, key in session.execute(select(ResearchStep, Hypothesis.key).outerjoin(
                 Hypothesis, Hypothesis.id == ResearchStep.hypothesis_id).where(
                 ResearchStep.id.in_(newest)))} if ids else {}
    agents: dict[str, list] = {}
    for bound in session.scalars(select(AgentBinding).where(
            AgentBinding.arena_id.in_(ids), AgentBinding.revoked == 0)
            .order_by(AgentBinding.grant_event_id)):
        agents.setdefault(bound.arena_id, []).append({
            "name": bound.agent_name, "paused": bool(bound.paused),
            "stance": json.loads(bound.grant_payload).get("stance"),
            "last_step": steps.get((bound.arena_id, bound.agent_name))})
    working = [{"arena_id": record.id, "name": record.user_id, "scenario": record.scenario,
                "status": record.status, "expires_at": _stringify(record.expires_at),
                "agents": agents.get(record.id, [])} for record in live]
    gone = [link.arena_id for link, record in rows if record is None or record not in live]
    # The record's own dates move when it is touched later; the event says when it ended.
    ended = {}
    for lab, at, payload in session.execute(select(Event.lab_id, Event.ts, Event.payload).where(
            Event.lab_id.in_(gone), Event.type == "status").order_by(Event.id)) if gone else ():
        if (json.loads(payload) if payload else {}).get("to") not in (None, "destroying"):
            ended[lab] = at
    return working, [{
        "arena_id": link.arena_id, "name": record.user_id if record else None,
        "status": record.status if record else None,
        "ended_at": _stringify(ended.get(link.arena_id))}
        for link, record in rows if link.arena_id in gone]


def _findings(session, campaign_id: str) -> list[dict]:
    db = Database()
    disclosure = campaigns._disclosure(db, campaign_id)
    result = []
    for row, needs, verified in resume.finding_needs(session, campaign_id, agent=False):
        recorded = disclosure.get(row.research_key)
        state = recorded["current"]["state"] if recorded else "internal"
        refuted = row.operator_verdict == "refuted"
        result.append({
            "finding_id": row.id, "arena_id": row.arena_id, "research_key": row.research_key,
            "title": row.title, "severity": row.severity, "cwe": row.cwe, "by": row.actor,
            "reported_at": _stringify(row.reported_at), "verdict": row.operator_verdict,
            "verified": verified, "relation": row.relation, "disclosure": state,
            "needs": [] if refuted else needs,
            "next": None if refuted else needs[0] if needs else AFTER[state]})
    return result


def _drafts(arenas: list[str]) -> list[dict]:
    """Reports that agents kept but have not sent (RE-03), in full: they are nowhere else."""
    db = Database()
    return [{"draft_id": draft["draft_id"], "arena_id": arena_id, "by": draft["actor"],
             "saved_at": str(draft["saved_at"]), "title": draft["fields"].get("title"),
             "fields": draft["fields"]}
            for arena_id in arenas for draft in finding_drafts.drafts(db, arena_id).values()
            if not draft["finding_id"]]


def _waiting(session, campaign_id: str, *, working: list, findings: list, drafts: list,
             focus: bool, known: dict) -> list[dict]:
    """What only the operator can move, the most blocking first."""
    items = [{"kind": "question", "ref": f"message:{row.id}", "text": row.text, "by": row.author,
              "at": _stringify(row.sent_at), "arena_id": row.arena_id, "count": 1}
             for row in session.scalars(select(Direction).where(
                 Direction.campaign_id == campaign_id, Direction.author_kind == "agent",
                 Direction.state != "done").order_by(Direction.id))]
    items += [{"kind": "budget", "ref": f"hypothesis:{row.key}", "count": 1,
               "text": json.loads(row.contract)["invariant"], "by": row.registered_by,
               "at": _stringify(row.registered_at), "arena_id": row.arena_id}
              for row in session.scalars(select(Hypothesis).where(
                  Hypothesis.scope == campaign_id, Hypothesis.status == "open",
                  Hypothesis.probes_used >= Hypothesis.probe_budget))]
    for item in findings:
        kind = (None if item["verdict"] == "refuted" else
                "verify" if not item["verified"] else
                "disclose" if not item["needs"] and item["disclosure"] in ("internal", "fixed",
                                                                          "regressed") else None)
        if kind:
            items.append({"kind": kind, "ref": f"finding:{item['finding_id']}", "count": 1,
                          "text": item["title"], "by": item["by"], "at": item["reported_at"],
                          "arena_id": item["arena_id"]})
    items += [{"kind": "draft", "ref": f"draft:{item['draft_id']}", "count": 1,
               "text": item["title"], "by": item["by"], "at": item["saved_at"],
               "arena_id": item["arena_id"]} for item in drafts]
    claims = dict(session.execute(select(Knowledge.author_kind, func.count()).where(
        Knowledge.campaign_id == campaign_id, Knowledge.state == "claim")
        .group_by(Knowledge.author_kind)).all())
    pinned = session.scalar(select(func.count()).select_from(CampaignSource).where(
        CampaignSource.campaign_id == campaign_id, CampaignSource.current == 1))
    for kind, count in (("claims", claims.get("agent", 0)), ("imported", claims.get("import", 0)),
                        ("stale", known["stale"]), ("no_focus", not focus),
                        ("no_source", not pinned), ("no_arena", not working)):
        if count:
            items.append({"kind": kind, "ref": None, "text": None, "by": None, "at": None,
                          "arena_id": None, "count": int(count)})
    return items


def overview(campaign: dict, since: datetime) -> dict:
    """Everything the page shows first, except the code map, which reads the repository."""
    campaign_id = campaign["campaign_id"]
    with Database()._session() as session:
        working, ended = _arenas(session, campaign_id)
        findings = _findings(session, campaign_id)
        drafts = _drafts([*[item["arena_id"] for item in working],
                          *[item["arena_id"] for item in ended]])
        messages = resume._directions(session, campaign_id, None, None)
        keys = dict(session.execute(select(Hypothesis.id, Hypothesis.key).where(
            Hypothesis.scope == campaign_id)).all())
        known = knowledge.counts(session, campaign_id)
        changed = resume.changes(session, campaign_id, since)
        return {
            "campaign": campaign, "since": _stringify(since),
            "now": {"working": working, "waiting": _waiting(
                session, campaign_id, working=working, findings=findings, drafts=drafts,
                focus=any(row.kind == "focus" for row in messages), known=known)},
            "changed": changed[:MAX_CHANGES],
            "changed_counts": dict(Counter(item["what"] for item in changed)),
            "more_changes": max(0, len(changed) - MAX_CHANGES),
            "direction": [{
                "id": row.id, "kind": row.kind, "text": row.text, "state": row.state,
                "hypothesis_id": keys.get(row.hypothesis_id), "agent": row.agent,
                "arena_id": row.arena_id, "author": row.author, "at": _stringify(row.sent_at)}
                for row in messages if row.kind in ("focus", "constraint", "question")],
            "hypotheses": {name: session.scalar(select(func.count()).select_from(
                Hypothesis).where(Hypothesis.scope == campaign_id, _state(name)))
                for name in STATES},
            "knowledge": known, "findings": findings, "drafts": drafts, "ended": ended}
