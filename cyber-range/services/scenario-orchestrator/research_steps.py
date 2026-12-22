"""The linked steps of a campaign: the ledger every tool page and trace reads (RE-02).

One row per action, projected from its event (``projection.py``). This module reads
them: a filtered page, and the trace from a finding to its hypothesis and steps.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import and_, func, or_, select

from database import Database, _stringify
from models import Finding, FindingEvidence, Hypothesis, ResearchStep

TOOLS = ("http", "exec", "browser", "poc", "file")
RESULTS = ("ok", "failed", "running")
# Why a step has no hypothesis, in words the operator can act on.
UNLINKED = {"none": "The action named no hypothesis.",
            "unrecorded": "Recorded before hypotheses were kept with each action, and "
                          "no record says which one it tested."}
MAX_TRACE_STEPS = 1000


def view(step: ResearchStep, hypothesis_key: str | None) -> dict:
    return {
        "id": step.id, "tool": step.tool, "arena_id": step.arena_id,
        "campaign_id": step.campaign_id, "actor": step.actor, "actor_kind": step.actor_kind,
        "hypothesis_id": hypothesis_key, "hypothesis_basis": step.basis,
        "hypothesis_note": UNLINKED.get(step.basis), "node": step.node, "method": step.method,
        "target": step.target, "result": step.result, "status": step.status,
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
               target: str | None = None, result: str | None = None,
               status: str | None = None, since: datetime | None = None,
               until: datetime | None = None) -> list:
    """SQL conditions for the filters given. ``status`` is a code or a class (``4xx``)."""
    S = ResearchStep
    found = [column == value for column, value in (
        (S.arena_id, arena_id), (S.campaign_id, campaign_id), (S.tool, tool),
        (S.actor, actor), (S.actor_kind, actor_kind), (S.hypothesis_id, hypothesis),
        (S.node, node), (S.method, method.upper() if method else None),
        (S.result, result)) if value is not None]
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
    import projection  # noqa: PLC0415

    with Database()._session() as session:
        if arena_id is not None:
            row = projection.find_hypothesis(session, arena_id, key)
            return row.id if row else 0
        return session.scalar(select(Hypothesis.id).where(
            Hypothesis.scope == campaign_id, Hypothesis.key == key)) or 0

