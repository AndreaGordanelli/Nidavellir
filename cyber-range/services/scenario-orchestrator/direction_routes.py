"""Routes of the direction channel (ADR-0023, RE-06)."""
from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, StringConstraints

import campaign_membership
import directions
import projection
import research_integrity as ri
import research_scope
from access import OPERATOR_ROLES, require_arena_member, require_operator
from arena_targets import arena_record
from auth import Principal, require_principal
from database import Database
from ratelimit import RATE_LIMIT_EXEC, limiter

router = APIRouter()
db = Database()

Message = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1,
                                           max_length=directions.MAX_TEXT)]


class DirectionRequest(BaseModel):
    model_config = {"extra": "forbid"}

    kind: Literal[directions.OPERATOR_KINDS]  # type: ignore[valid-type]
    text: Message
    hypothesis_id: str | None = Field(default=None, min_length=1, max_length=80)
    step_id: int | None = Field(default=None, ge=1)
    agent: str | None = Field(default=None, min_length=1, max_length=128)
    reply_to: int | None = Field(default=None, ge=1)
    # From an arena page: only the agents of that arena, instead of the campaign's.
    this_arena_only: bool = False


class QuestionRequest(BaseModel):
    model_config = {"extra": "forbid"}

    text: Message
    hypothesis_id: str | None = Field(default=None, min_length=1, max_length=80)


class ReceiptRequest(BaseModel):
    model_config = {"extra": "forbid"}

    state: Literal["acknowledged", "done"]
    reply: Message | None = None


def _agent_only(principal: Principal) -> None:
    if principal.role in OPERATOR_ROLES:
        raise HTTPException(status_code=403, detail="only a bound agent receives messages")


def _sent(arena_id: str | None, campaign_id: str | None, message_id: int) -> dict:
    messages = directions.thread(arena_id=arena_id, campaign_id=campaign_id)["messages"]
    return next(item for item in messages if item["id"] == message_id)


@router.get("/arenas/{instance_id}/directions")
def list_arena_directions(instance_id: str, before: int | None = Query(default=None, ge=1),
                          limit: int = Query(default=50, ge=1, le=200),
                          principal: Principal = Depends(require_principal)):
    """The messages of the arena's campaign, or of the arena when it has none."""
    require_operator(principal)
    arena_record(instance_id)
    return directions.thread(arena_id=instance_id, before=before, limit=limit,
                             campaign_id=research_scope.of(instance_id).campaign_id)


@router.post("/arenas/{instance_id}/directions", status_code=201)
def send_arena_direction(instance_id: str, req: DirectionRequest,
                         principal: Principal = Depends(require_principal)):
    require_operator(principal)
    arena_record(instance_id)
    if db.eval_trial_of_arena(instance_id):
        raise HTTPException(status_code=409, detail="an evaluation trial takes no direction: "
                                                    "it would no longer measure the agent")
    with research_scope.guard(instance_id) as (scope, session):
        body = req.model_dump(exclude={"this_arena_only"})
        if scope.campaign_id and not req.this_arena_only and req.kind != "answer":
            # The hypothesis is named as this arena knows it, whatever the message's reach.
            if req.hypothesis_id:
                row = projection.find_hypothesis(session, instance_id, req.hypothesis_id)
                body["hypothesis_id"] = row.key if row else req.hypothesis_id
            target = {"arena_id": None, "campaign_id": scope.campaign_id}
        else:
            target = {"arena_id": instance_id, "campaign_id": scope.campaign_id}
        message_id = directions.send(session, author=principal.name, **target, **body)
    return _sent(instance_id, scope.campaign_id, message_id)


@router.get("/research/campaigns/{campaign_id}/directions")
def list_campaign_directions(campaign_id: str, before: int | None = Query(default=None, ge=1),
                             limit: int = Query(default=50, ge=1, le=200),
                             principal: Principal = Depends(require_principal)):
    require_operator(principal)
    _campaign(campaign_id)
    return directions.thread(arena_id=None, campaign_id=campaign_id, before=before, limit=limit)


@router.post("/research/campaigns/{campaign_id}/directions", status_code=201)
def send_campaign_direction(campaign_id: str, req: DirectionRequest,
                            principal: Principal = Depends(require_principal)):
    """To every agent working in the campaign, now or in an arena it gets later."""
    require_operator(principal)
    _campaign(campaign_id)
    try:
        with db.guarded(campaign_membership.lock_key(campaign_id)) as session:
            message_id = directions.send(
                session, arena_id=None, campaign_id=campaign_id, author=principal.name,
                **req.model_dump(exclude={"this_arena_only"}))
    except ri.ResearchRefused as exc:
        raise research_scope.refused(exc) from exc
    return _sent(None, campaign_id, message_id)


def _campaign(campaign_id: str) -> None:
    if db.get_campaign(campaign_id) is None:
        raise HTTPException(status_code=404, detail="campaign not found")


@router.post("/directions/{message_id}/close")
def close_direction(message_id: int, principal: Principal = Depends(require_principal)):
    """Withdraw a message, or close an agent's question without an answer."""
    require_operator(principal)
    with db._session() as session:
        row = session.get(directions.Direction, message_id)
        if row is None:
            raise HTTPException(status_code=404, detail="message not found")
        if row.state != "done":
            db._append_event(session, row.arena_id or projection.CAMPAIGN_SCOPE + row.campaign_id,
                             principal.name, projection.CLOSED_EVENT, {"id": message_id})
            session.commit()
    return {"id": message_id, "state": "done"}


# --- the agent's side ---------------------------------------------------------------


@router.post("/arenas/{instance_id}/directions/deliver")
def deliver_directions(instance_id: str, everything: bool = False,
                       principal: Principal = Depends(require_principal)):
    """What waits for this agent; the gateway calls it after every tool call. Allowed
    while the binding is paused: a pause halts actions, and the reason may be here."""
    _agent_only(principal)
    require_arena_member(principal, instance_id)
    with db._session() as session:  # almost always nothing: no lock and no write for that
        if not directions.waiting(session, instance_id, principal.name, everything=everything):
            return {"messages": []}
    with research_scope.guard(instance_id) as (_, session):
        return {"messages": directions.deliver(session, instance_id, principal.name,
                                               everything=everything)}


@router.post("/arenas/{instance_id}/directions/ask", status_code=201)
@limiter.limit(RATE_LIMIT_EXEC)
def ask_operator(request: Request, instance_id: str, req: QuestionRequest,
                 principal: Principal = Depends(require_principal)):
    _agent_only(principal)
    require_arena_member(principal, instance_id)
    with research_scope.guard(instance_id) as (_, session):
        message_id = directions.ask(session, instance_id, principal.name, req.text,
                                    req.hypothesis_id)
    return {"message_id": message_id, "state": "sent",
            "note": "Go on with your other work: the answer comes with a later tool result."}


@router.post("/arenas/{instance_id}/directions/{message_id}/receipt")
@limiter.limit(RATE_LIMIT_EXEC)
def answer_direction(request: Request, instance_id: str, message_id: int, req: ReceiptRequest,
                     principal: Principal = Depends(require_principal)):
    _agent_only(principal)
    require_arena_member(principal, instance_id)
    with research_scope.guard(instance_id) as (_, session):
        return directions.respond(session, instance_id, principal.name, message_id, req.state,
                                  req.reply)
