"""The direction channel between the operator and working agents (ADR-0023, RE-06).

An operator's message waits in the orchestrator until an agent it is for makes its
next gateway call; the gateway attaches it to that answer. Text an agent or a target
produced never enters an agent's queue: only a human author's rows are delivered.
"""
from __future__ import annotations

from sqlalchemy import and_, func, or_, select

import projection
import research_integrity as ri
import research_steps
from database import Database, _stringify
from models import Direction, DirectionReceipt, Hypothesis, ResearchStep

OPERATOR_KINDS = ("focus", "constraint", "question", "stop_hypothesis", "answer")
MAX_TEXT = 4000
MAX_OPEN_QUESTIONS = 20
MAX_DELIVERED = 20  # at once; the rest follow with the next call

HOW_TO_ANSWER = {
    "focus": "Work on this first. Acknowledge it; mark it done when it is finished.",
    "constraint": "Applies until the operator withdraws it. Acknowledge it.",
    "question": "Answer with `reply` and state done. It need not stop your other work.",
    "stop_hypothesis": "The hypothesis is closed; probes that cite it are refused. "
                       "Acknowledge it and move on.",
    "answer": "The answer to your question. Acknowledge it.",
}


def _named(session, rows: list[Direction]) -> tuple[dict, dict]:
    hypotheses = dict(session.execute(select(Hypothesis.id, Hypothesis.key).where(
        Hypothesis.id.in_([r.hypothesis_id for r in rows if r.hypothesis_id]))).all())
    steps = {step.id: research_steps.view(step, key) for step, key in session.execute(
        select(ResearchStep, Hypothesis.key)
        .outerjoin(Hypothesis, Hypothesis.id == ResearchStep.hypothesis_id)
        .where(ResearchStep.id.in_([r.step_id for r in rows if r.step_id])))}
    return hypotheses, steps


def _for_agent(row: Direction, hypotheses: dict, steps: dict) -> dict:
    step = steps.get(row.step_id)
    # What the operation was asked or answered is not repeated here: it is a target's or
    # another agent's text, and this channel carries the operator's words only.
    message = {
        "message_id": row.id, "from": f"operator {row.author}", "kind": row.kind,
        "text": row.text, "hypothesis_id": hypotheses.get(row.hypothesis_id),
        "about": None if step is None else {key: step[key] for key in (
            "arena_id", "tool", "method", "status", "digest", "job_id", "hypothesis_id")},
        "in_reply_to": row.reply_to, "sent_at": _stringify(row.sent_at),
        "to_do": HOW_TO_ANSWER[row.kind]}
    return {key: value for key, value in message.items() if value is not None}


def waiting(session, arena_id: str, agent: str, *, everything: bool = False) -> list[Direction]:
    """Open operator messages for this agent, oldest first: those it has not received,
    or ``everything`` still open for a session that starts without memory."""
    campaign_id = projection.campaign_id_of(session, arena_id)
    query = select(Direction).where(
        Direction.author_kind == "human", Direction.state != "done",
        or_(Direction.agent.is_(None), Direction.agent == agent),
        or_(Direction.arena_id == arena_id, and_(
            Direction.arena_id.is_(None), Direction.campaign_id == campaign_id)))
    if not everything:
        query = query.where(~select(DirectionReceipt.agent).where(
            DirectionReceipt.direction_id == Direction.id,
            DirectionReceipt.agent == agent).exists())
    return list(session.scalars(query.order_by(Direction.id).limit(MAX_DELIVERED)))


def shared_digest(agent: str, arena_id: str, digest: str) -> bool:
    """Whether an operator sent this agent a message about that stored request."""
    with Database()._session() as session:
        return session.scalar(select(Direction.id).join(
            DirectionReceipt, DirectionReceipt.direction_id == Direction.id).join(
            ResearchStep, ResearchStep.id == Direction.step_id).where(
            DirectionReceipt.agent == agent, ResearchStep.arena_id == arena_id,
            ResearchStep.digest == digest).limit(1)) is not None


def deliver(session, arena_id: str, agent: str, *, everything: bool = False) -> list[dict]:
    """Hand over what waits and record that it was handed over. The caller holds the
    scope's lock, so two calls at once cannot both deliver a message."""
    rows = waiting(session, arena_id, agent, everything=everything)
    new = {row.id for row in rows} - set(session.scalars(select(
        DirectionReceipt.direction_id).where(DirectionReceipt.agent == agent)))
    messages = [_for_agent(row, *_named(session, [row])) for row in rows]
    if new:
        Database._append_event(session, arena_id, agent, projection.RECEIPT_EVENT,
                               {"ids": sorted(new), "state": "delivered"})
    return messages


def respond(session, arena_id: str, agent: str, message_id: int, state: str,
            reply: str | None) -> dict:
    """An agent acknowledges or finishes a message it received."""
    row = session.get(Direction, message_id)
    receipt = session.get(DirectionReceipt, (message_id, agent))
    if row is None or receipt is None:
        raise ri.ResearchRefused("unknown_message", "no message with this id was delivered to you",
                                 status=404)
    if row.kind == "constraint" and state == "done":
        raise ri.ResearchRefused("constraint_stands", "a constraint applies until the operator "
                                 "withdraws it; acknowledge it instead")
    if row.kind == "question" and state == "done" and not reply:
        raise ri.ResearchRefused("reply_required", "answer the question in `reply`", status=422)
    Database._append_event(session, arena_id, agent, projection.RECEIPT_EVENT, {
        "ids": [message_id], "state": state, "reply": reply})
    return {"message_id": message_id, "state": state}


def ask(session, arena_id: str, agent: str, text: str, hypothesis_id: str | None) -> int:
    """An agent's question. It waits for the operator; the agent does not."""
    waiting_for_answer = session.scalar(select(func.count()).select_from(Direction).where(
        Direction.author == agent, Direction.author_kind == "agent",
        Direction.arena_id == arena_id, Direction.state != "done"))
    if waiting_for_answer >= MAX_OPEN_QUESTIONS:
        raise ri.ResearchRefused("too_many_questions", f"{waiting_for_answer} of your questions "
                                 "are still open here; go on without the answer", status=429)
    row = _hypothesis(session, arena_id, None, hypothesis_id)
    return Database._append_event(session, arena_id, agent, projection.DIRECTION_EVENT, {
        "author_kind": "agent", "kind": "question", "text": text,
        "hypothesis_row": row.id if row else None}).id


def _hypothesis(session, arena_id: str | None, campaign_id: str | None,
                cited: str | None) -> Hypothesis | None:
    if cited is None:
        return None
    row = (projection.find_hypothesis(session, arena_id, cited) if arena_id else
           session.scalar(select(Hypothesis).where(Hypothesis.scope == campaign_id,
                                                   Hypothesis.key == cited)))
    if row is None:
        raise ri.ResearchRefused("unknown_hypothesis", f"hypothesis {cited!r} is not registered "
                                 "here", status=404)
    return row


def send(session, *, arena_id: str | None, campaign_id: str | None, author: str, kind: str,
         text: str, hypothesis_id: str | None, step_id: int | None, agent: str | None,
         reply_to: int | None) -> int:
    """An operator's message. Stopping a hypothesis takes effect here, not when an
    agent reads it: it is closed in the same transaction and the probe gate refuses it."""
    row = _hypothesis(session, arena_id, campaign_id, hypothesis_id)
    if step_id is not None:
        step = session.get(ResearchStep, step_id)
        if step is None or not (step.arena_id == arena_id or (
                campaign_id is not None and step.campaign_id == campaign_id)):
            raise ri.ResearchRefused("unknown_step", "that operation is not part of this research",
                                     status=404)
    if kind == "answer":
        asked = session.get(Direction, reply_to or 0)
        if asked is None or asked.author_kind != "agent" or not (
                asked.arena_id == arena_id or (
                    campaign_id is not None and asked.campaign_id == campaign_id)):
            raise ri.ResearchRefused("unknown_question", "an answer names an agent's question",
                                     status=404)
        # It goes back to who asked, where they asked.
        arena_id, agent = asked.arena_id, asked.author
    elif reply_to is not None:
        raise ri.ResearchRefused("not_an_answer", "only an answer replies to a question",
                                 status=422)
    if kind == "stop_hypothesis":
        if row is None:
            raise ri.ResearchRefused("hypothesis_required", "name the hypothesis to stop",
                                     status=422)
        if row.status != "open":
            raise ri.ResearchRefused("hypothesis_closed", f"hypothesis {row.key!r} is already "
                                     f"tested ({row.outcome})")
        Database._append_event(session, row.arena_id, author, ri.HYPOTHESIS_TESTED, {
            "hypothesis_id": row.contract_id, "contract_digest": row.contract_digest,
            "outcome": "inconclusive", "note": f"Stopped by the operator: {text}"[:1024],
            "finding_ids": []})
    return Database._append_event(
        session, arena_id or projection.CAMPAIGN_SCOPE + str(campaign_id), author,
        projection.DIRECTION_EVENT, {
            "author_kind": "human", "kind": kind, "text": text, "agent": agent,
            "hypothesis_row": row.id if row else None, "step_id": step_id,
            "reply_to": reply_to}).id


def thread(*, arena_id: str | None, campaign_id: str | None, before: int | None = None,
           limit: int = 50) -> dict:
    """Both directions, newest first, with what each agent did with every message."""
    where = [Direction.campaign_id == campaign_id] if campaign_id else [
        Direction.arena_id == arena_id]
    query = select(Direction).where(*where)
    if before:
        query = query.where(Direction.id < before)
    with Database()._session() as session:
        rows = list(session.scalars(query.order_by(Direction.id.desc()).limit(limit)))
        hypotheses, steps = _named(session, rows)
        receipts: dict[int, list] = {}
        for item in session.scalars(select(DirectionReceipt).where(
                DirectionReceipt.direction_id.in_([row.id for row in rows]))
                .order_by(DirectionReceipt.delivered_at)):
            receipts.setdefault(item.direction_id, []).append({
                "agent": item.agent, "state": item.state, "reply": item.reply,
                "delivered_at": _stringify(item.delivered_at),
                "updated_at": _stringify(item.updated_at)})
        return {"campaign_id": campaign_id, "arena_id": arena_id, "messages": [{
            "id": row.id, "arena_id": row.arena_id, "agent": row.agent, "author": row.author,
            "author_kind": row.author_kind, "kind": row.kind, "text": row.text,
            "hypothesis_id": hypotheses.get(row.hypothesis_id), "step": steps.get(row.step_id),
            "reply_to": row.reply_to, "state": row.state, "sent_at": _stringify(row.sent_at),
            "closed_by": row.closed_by, "closed_at": _stringify(row.closed_at),
            "receipts": receipts.get(row.id, [])} for row in rows]}


def open_questions(limit: int = 40) -> list[dict]:
    """Agents' questions still waiting for an operator, for the attention list."""
    with Database()._session() as session:
        return [{"id": row.id, "arena_id": row.arena_id, "author": row.author, "text": row.text,
                 "at": _stringify(row.sent_at)} for row in session.scalars(select(Direction).where(
                     Direction.author_kind == "agent", Direction.state != "done")
                     .order_by(Direction.id.desc()).limit(limit))]
