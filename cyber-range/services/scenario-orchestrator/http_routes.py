"""Reading the HTTP ledger: pages, one transaction, comparison and saved pairs.

Sending stays in ``api.py``, behind the action boundary. The ledger page comes from
the ``research_steps`` table; bodies come from the content store, by digest.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

import bindings
import config
import http_comparisons
import http_transactions
import research_steps
from access import require_binding, require_operator
from auth import Principal, require_principal
from database import Database
from ratelimit import RATE_LIMIT_EXEC, limiter

router = APIRouter()
db = Database()


def arena_record(instance_id: str) -> dict:
    """A deployment record in any state: research records outlive their arena."""
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    return record


def _utc(value: datetime | None) -> datetime | None:
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value and value.tzinfo else value


class StepFilters:
    """The query parameters every step list accepts."""

    def __init__(self, actor: str | None = Query(default=None, max_length=128),
                 actor_kind: str | None = Query(default=None, pattern="^(agent|human)$"),
                 hypothesis_id: str | None = Query(default=None, max_length=80),
                 unlinked: bool = False,
                 node: str | None = Query(default=None, max_length=64),
                 method: str | None = Query(default=None, max_length=32),
                 target: str | None = Query(default=None, max_length=512),
                 result: str | None = Query(default=None, pattern="^(ok|failed|running)$"),
                 status: str | None = Query(default=None, pattern=r"^([1-5]xx|\d{1,3})$"),
                 since: datetime | None = None, until: datetime | None = None):
        self.hypothesis_id = hypothesis_id
        self.values = {"actor": actor, "actor_kind": actor_kind, "unlinked": unlinked,
                       "node": node, "method": method, "target": target, "result": result,
                       "status": status, "since": _utc(since), "until": _utc(until)}

    def within(self, *, arena_id: str | None = None, campaign_id: str | None = None) -> dict:
        row = (research_steps.hypothesis_row_id(arena_id, campaign_id, self.hypothesis_id)
               if self.hypothesis_id else None)
        return {**self.values, "arena_id": arena_id, "campaign_id": campaign_id,
                "hypothesis": row}


@router.get("/arenas/{instance_id}/http/transactions")
@limiter.limit(RATE_LIMIT_EXEC)
def list_arena_http_transactions(
        request: Request, instance_id: str, filters: StepFilters = Depends(),
        limit: int = Query(default=config.HTTP_TRANSACTIONS_LIST_LIMIT, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        principal: Principal = Depends(require_principal)):
    """Every request sent in the arena, newest first. A request sent twice is two
    rows with one digest."""
    arena_record(instance_id)
    require_binding(principal, instance_id, bindings.CAP_EXEC)
    page = research_steps.page({**filters.within(arena_id=instance_id), "tool": "http"},
                               limit=limit, offset=offset)
    return {**{key: page[key] for key in ("total", "offset", "limit")},
            "transactions": [_ledger_row(step) for step in page["steps"]]}


def _ledger_row(step: dict) -> dict:
    return {**step, "created_at": step["at"],
            "summary": {"method": step["method"], "path": step["target"], "node": step["node"],
                        "status": step["status"], "response_bytes": step["response_bytes"]}}


def stored_transaction(instance_id: str, digest: str):
    try:
        return http_transactions.get(instance_id, digest)
    except http_transactions.HttpTransactionError as exc:
        detail = str(exc)
        if "digest" in detail and "invalid" in detail:
            raise HTTPException(status_code=422, detail=detail) from exc
        raise HTTPException(status_code=404, detail=detail) from exc


@router.get("/arenas/{instance_id}/http/transactions/{digest}")
@limiter.limit(RATE_LIMIT_EXEC)
def get_arena_http_transaction(
    request: Request,
    instance_id: str,
    digest: str,
    principal: Principal = Depends(require_principal),
):
    """Retrieve one stored HTTP transaction envelope by digest."""
    arena_record(instance_id)
    require_binding(principal, instance_id, bindings.CAP_EXEC)
    manifest, envelope = readable_transaction(instance_id, digest, principal)
    return {"manifest": manifest, "transaction": envelope}


def readable_transaction(instance_id: str, digest: str, principal: Principal):
    stored = stored_transaction(instance_id, digest)
    if (principal.role == "agent" and stored[0].get("actor") != principal.name
            and not db.has_http_capture(instance_id, principal.name, digest)):
        raise HTTPException(status_code=403, detail="Agent comparison and credential reuse require its own captured transaction")
    return stored


@router.get("/arenas/{instance_id}/http/transactions/{digest}/preview")
def preview_http_transaction(instance_id: str, digest: str,
                             principal: Principal = Depends(require_principal)):
    arena_record(instance_id)
    require_binding(principal, instance_id, bindings.CAP_EXEC)
    return http_comparisons.view(*readable_transaction(instance_id, digest, principal))


@router.get("/arenas/{instance_id}/http/comparison")
def compare_http_transactions(instance_id: str, left: str = Query(max_length=71),
                              right: str = Query(max_length=71),
                              principal: Principal = Depends(require_principal)):
    arena_record(instance_id)
    require_binding(principal, instance_id, bindings.CAP_EXEC)
    return http_comparisons.compare(readable_transaction(instance_id, left, principal),
                                    readable_transaction(instance_id, right, principal))


class ComparedTransaction(BaseModel):
    digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    label: str = Field(min_length=1, max_length=80)


class HttpRequestGroup(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    notes: str = Field(default="", max_length=2000)
    left: ComparedTransaction
    right: ComparedTransaction


@router.post("/arenas/{instance_id}/http/request-groups")
def save_http_request_group(instance_id: str, req: HttpRequestGroup,
                            principal: Principal = Depends(require_principal)):
    """Save an immutable named A/B group; transaction bodies/credentials stay in their store."""
    require_operator(principal)
    arena_record(instance_id)
    for item in (req.left, req.right):
        stored_transaction(instance_id, item.digest)
    if req.left.digest == req.right.digest:
        raise HTTPException(status_code=422, detail="Choose two distinct transactions")
    group = {"group_id": uuid.uuid4().hex, **req.model_dump()}
    db.record_event(instance_id, "http_request_group", group, actor=principal.name)
    return group


@router.get("/arenas/{instance_id}/http/request-groups")
def list_http_request_groups(instance_id: str, before: int | None = Query(default=None, ge=1),
                             limit: int = Query(default=25, ge=1, le=100),
                             principal: Principal = Depends(require_principal)):
    require_operator(principal)
    arena_record(instance_id)
    events = db.list_events(instance_id, limit=limit + 1, types=("http_request_group",), before_id=before)
    return {"groups": [event["payload"] for event in events[:limit]],
            "next_before": events[limit - 1]["id"] if len(events) > limit else None}
