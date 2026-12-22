"""The linked steps of a campaign: the ledger every tool page and trace reads (RE-02).

One row per action, projected from its event (``projection.py``). This module reads
them: a filtered page, and the trace from a finding to its hypothesis and steps.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import and_, case, func, or_, select

import projection
import redaction
from auth import Principal
from database import Database, _stringify
from models import Finding, FindingEvidence, Hypothesis, ResearchStep

TOOLS = ("http", "exec", "browser", "poc", "file", "code")
RESULTS = ("ok", "failed", "running")
# Why a step has no hypothesis, in words the operator can act on.
UNLINKED = {"none": "The action named no hypothesis.",
            "unrecorded": "Recorded before hypotheses were kept with each action, and "
                          "no record says which one it tested."}
MAX_TRACE_STEPS = 1000


def record_failure(instance_id: str, principal: Principal, tool: str, *, node: str,
                   target: str, hypothesis_id: str | None, error: str | None,
                   method: str | None = None, account: str | None = None) -> None:
    """RE-02: an action that got no answer still spent a probe, so it is a step."""
    Database().record_event(instance_id, projection.FAILED_EVENT, {
        "tool": tool, "node": node, "target": target[:512], "method": method, "account": account,
        "hypothesis_id": hypothesis_id, "error": redaction.redact(str(error or "failed"))[:512]},
        actor=principal.name)


def view(step: ResearchStep, hypothesis_key: str | None) -> dict:
    return {
        "id": step.id, "tool": step.tool,
        # An operator reads code from the campaign, not from an arena.
        "arena_id": None if step.arena_id.startswith(projection.CAMPAIGN_SCOPE) else step.arena_id,
        "campaign_id": step.campaign_id, "actor": step.actor, "actor_kind": step.actor_kind,
        "hypothesis_id": hypothesis_key, "hypothesis_basis": step.basis,
        "hypothesis_note": UNLINKED.get(step.basis), "node": step.node, "method": step.method,
        "target": step.target, "route": step.route, "account": step.account,
        "result": step.result, "status": step.status,
        "response_bytes": step.response_bytes, "elapsed_ms": step.elapsed_ms,
        "digest": step.digest, "job_id": step.job_id, "replay_of": step.replay_of,
        "at": _stringify(step.at)}


def _like(text: str) -> str:
    """The text itself, for LIKE: its wildcards are characters to match."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def conditions(*, arena_id: str | None = None, campaign_id: str | None = None,
               tool: str | None = None, actor: str | None = None,
               actor_kind: str | None = None, hypothesis: int | None = None,
               unlinked: bool = False, node: str | None = None, method: str | None = None,
               target: str | None = None, route: str | None = None,
               digest: str | None = None,
               result: str | None = None,
               status: str | None = None, since: datetime | None = None,
               until: datetime | None = None) -> list:
    """SQL conditions for the filters given. ``status`` is a code or a class (``4xx``)."""
    S = ResearchStep
    found = [column == value for column, value in (
        (S.arena_id, arena_id), (S.campaign_id, campaign_id), (S.tool, tool),
        (S.actor, actor), (S.actor_kind, actor_kind), (S.hypothesis_id, hypothesis),
        (S.node, node), (S.method, method.upper() if method else None),
        (S.route, route), (S.digest, digest), (S.result, result)) if value is not None]
    if unlinked:
        found.append(S.hypothesis_id.is_(None))
    if target:
        found.append(S.target.like(_like(target), escape="\\"))
    if status:
        if status.endswith("xx"):
            floor = int(status[0]) * 100
            found.append(and_(S.status >= floor, S.status < floor + 100))
        else:
            found.append(S.status == int(status))
    if since:
        found.append(S.at >= since)
    if until:
        found.append(S.at <= until)
    return found


def page(filters: dict, *, limit: int = 50, offset: int = 0, before: int | None = None) -> dict:
    """Newest first. ``total`` counts every match, whatever the page."""
    where = conditions(**filters)
    query = (select(ResearchStep, Hypothesis.key)
             .outerjoin(Hypothesis, Hypothesis.id == ResearchStep.hypothesis_id).where(*where))
    if before is not None:
        query = query.where(ResearchStep.id < before)
    with Database()._session() as session:
        total = session.scalar(select(func.count()).select_from(ResearchStep).where(*where))
        rows = session.execute(query.order_by(ResearchStep.id.desc())
                               .offset(offset).limit(limit)).all()
    return {"total": total, "offset": offset, "limit": limit,
            "steps": [view(step, key) for step, key in rows]}


def routes(filters: dict, *, limit: int = 200) -> dict:
    """The HTTP steps grouped by method and route, most recently used first."""
    S = ResearchStep
    where = conditions(**filters, tool="http")

    def answered(floor):
        return func.sum(case((and_(S.status >= floor, S.status < floor + 100), 1), else_=0))
    query = (select(S.method, S.route, func.count(), func.max(S.id), func.max(S.at),
                    func.count(func.distinct(S.hypothesis_id)),
                    *(answered(floor) for floor in (200, 300, 400, 500)),
                    func.sum(case((S.result == "failed", 1), else_=0)))
             .where(*where).group_by(S.method, S.route).order_by(func.max(S.id).desc()))
    with Database()._session() as session:
        total = session.scalar(select(func.count()).select_from(
            select(S.method).where(*where).group_by(S.method, S.route).subquery()))
        return {"total": total, "routes": [
            {"method": row[0], "route": row[1], "requests": row[2], "newest_step": row[3],
             "last_at": _stringify(row[4]), "hypotheses": row[5],
             "answers": {"2xx": row[6], "3xx": row[7], "4xx": row[8], "5xx": row[9],
                         "failed": row[10]}} for row in session.execute(query.limit(limit))]}


def link(step_id: int, arena_id: str, hypothesis_id: str, actor: str) -> dict | None:
    """Say afterwards which hypothesis an action tested. It charges nothing."""
    with Database()._session() as session:
        row = projection.find_hypothesis(session, arena_id, hypothesis_id)
        step = session.get(ResearchStep, step_id)
        if row is None or step is None or step.arena_id != arena_id:
            return None
        Database._append_event(session, arena_id, actor, projection.LINK_EVENT, {
            "links": [{"step": step_id, "hypothesis_id": hypothesis_id, "basis": "linked"}]})
        session.commit()
        return view(step, row.key)


def trace(finding_id: str) -> dict | None:
    """A finding, the hypothesis it answers and every step taken for either, in one
    query: the steps of that hypothesis, and those that produced cited evidence."""
    cited = select(FindingEvidence.digest).where(FindingEvidence.finding_id == Finding.id)
    # A digest names content, and two arenas can hold the same bytes: count a step
    # only in the arena the finding cites it from.
    where_cited = select(FindingEvidence.arena_id).where(FindingEvidence.finding_id == Finding.id)
    query = (select(Finding, Hypothesis, ResearchStep)
             .outerjoin(Hypothesis, Hypothesis.id == Finding.hypothesis_id)
             .outerjoin(ResearchStep, or_(
                 ResearchStep.hypothesis_id == Finding.hypothesis_id,
                 and_(ResearchStep.digest.in_(cited), ResearchStep.arena_id.in_(where_cited))))
             .where(Finding.id == finding_id)
             .order_by(ResearchStep.id).limit(MAX_TRACE_STEPS + 1))
    db = Database()
    with db._session() as session:
        rows = session.execute(query).all()
        if not rows:
            return None
        finding, hypothesis, _ = rows[0]
        steps = [step for _, _, step in rows if step is not None]
        return {
            "finding": db.finding_dict(finding),
            "hypothesis": None if hypothesis is None else {
                "id": hypothesis.key, "arena_id": hypothesis.arena_id,
                "status": hypothesis.status, "outcome": hypothesis.outcome,
                "probes_used": hypothesis.probes_used, "probe_budget": hypothesis.probe_budget},
            "hypothesis_note": None if hypothesis is not None else
            "No record names the hypothesis this finding answers.",
            "steps": [view(step, hypothesis.key if hypothesis is not None
                           and step.hypothesis_id == hypothesis.id else None)
                      for step in steps[:MAX_TRACE_STEPS]],
            "truncated": len(steps) > MAX_TRACE_STEPS}


def hypothesis_row_id(arena_id: str | None, campaign_id: str | None, key: str) -> int:
    """The row a filter names, or 0 (no match) when it names none."""
    with Database()._session() as session:
        if arena_id is not None:
            row = projection.find_hypothesis(session, arena_id, key)
            return row.id if row else 0
        return session.scalar(select(Hypothesis.id).where(
            Hypothesis.scope == campaign_id, Hypothesis.key == key)) or 0

