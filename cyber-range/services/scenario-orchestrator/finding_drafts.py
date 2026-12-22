"""A finding report is kept before it is checked (RE-03).

A report refused for its format used to be gone: the agent had to write it again. Now
its text is first saved as a draft (a ``finding_draft`` event), then checked, and the
answer lists every gap at once. The next call names the draft and sends only what
changed. A draft is not a finding: it is never scored, validated or shown as one.
"""
from __future__ import annotations

import json
import uuid

from pydantic import ValidationError

EVENT = "finding_draft"
MAX_BYTES = 256 * 1024
_DROPPED = (None, "")
_PLACEHOLDER = {"title": "untitled"}  # lets the other fields be checked


class DraftRefused(Exception):
    """The report cannot even be kept; the reason is safe to return."""


def drafts(db, arena_id: str, actor: str | None = None) -> dict[str, dict]:
    """draft_id -> its newest text, with the finding it became, oldest first."""
    found: dict[str, dict] = {}
    for event in reversed(db.list_events(arena_id, limit=None, types=(EVENT, "finding"))):
        payload = event.get("payload") or {}
        draft_id = payload.get("draft_id")
        if not draft_id:
            continue
        if event["type"] == EVENT:
            if actor is None or event["actor"] == actor:
                found[draft_id] = {"draft_id": draft_id, "actor": event["actor"],
                                   "fields": payload["fields"], "saved_at": event["ts"],
                                   "finding_id": (found.get(draft_id) or {}).get("finding_id")}
        elif draft_id in found:
            found[draft_id]["finding_id"] = payload.get("finding_id")
    return found


def save(db, arena_id: str, actor: str, report: dict) -> dict:
    """Merge ``report`` onto the draft it names (null or "" drops a field) and store it.
    The same text sent again keeps its draft."""
    changes = {key: value for key, value in report.items() if key != "draft_id"}
    mine = drafts(db, arena_id, actor)
    draft = mine.get(report["draft_id"]) if isinstance(report.get("draft_id"), str) else None
    if report.get("draft_id") and draft is None:
        raise DraftRefused("no draft of yours has this draft_id; omit it to start a new one")
    if draft is None:
        fields = {key: value for key, value in changes.items() if value not in _DROPPED}
        draft = next((d for d in mine.values()
                      if d["fields"] == fields and not d["finding_id"]), None)
        if draft is not None:
            return draft
        draft = {"draft_id": uuid.uuid4().hex[:12], "fields": {}, "finding_id": None}
    if draft["finding_id"]:
        return draft
    fields = {key: value for key, value in {**draft["fields"], **changes}.items()
              if value not in _DROPPED}
    size = len(json.dumps(fields, ensure_ascii=False).encode("utf-8", "replace"))
    if size > MAX_BYTES:
        raise DraftRefused(f"the report is {size} bytes; at most {MAX_BYTES} are kept")
    db.record_event(arena_id, EVENT, {"draft_id": draft["draft_id"], "fields": fields},
                    actor=actor)
    return {**draft, "fields": fields}


def format_gaps(model, fields: dict) -> tuple[list[dict], object | None]:
    """Every format problem, and the report without the fields that have one."""
    gaps = [{"field": name, "problem": "unknown field. Send its text under an accepted name "
             f"and drop this one with {name}=\"\". Accepted: " + ", ".join(model.model_fields)}
            for name in fields if name not in model.model_fields]
    known = {key: value for key, value in fields.items() if key in model.model_fields}
    try:
        return gaps, model.model_validate(known)
    except ValidationError as exc:
        bad = set()
        for item in exc.errors(include_url=False, include_context=False):
            where = [str(part) for part in item["loc"]] or ["report"]
            problem, given = item["msg"], item.get("input")
            if item["type"].endswith("too_long") and hasattr(given, "__len__"):
                problem += f" (it has {len(given)})"
            gaps.append({"field": ".".join(where), "problem": problem})
            bad.add(where[0])
    rest = {key: value for key, value in known.items() if key not in bad}
    try:
        return gaps, model.model_validate({**_PLACEHOLDER, **rest})
    except ValidationError:
        return gaps, None
