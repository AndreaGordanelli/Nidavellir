"""Give older steps their hypothesis (RE-02). Runs once, and only appends events.

Before RE-02 an action's event did not say which hypothesis it tested. Two other
records do. The span of the same call holds its input, so it states the hypothesis.
And research mode charged a probe just before each action, so when every probe an
agent had outstanding named one hypothesis, the action tested that one. Anything
less certain is left ``unrecorded``; nothing is guessed.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import select

import http_transactions
import projection
import research_integrity as ri
from database import Database
from models import (
    Event, Finding, FindingEvidence, Hypothesis, ProjectionState, ResearchStep, Span,
)
from timeutil import db_now

NAME = "step-links"
ACTOR = "import"
BATCH = 500
# An action answers within this; an older unanswered probe belongs to one that failed.
OUTSTANDING = timedelta(minutes=10)
_HYPOTHESIS = re.compile(r'"hypothesis_id"\s*:\s*"([^"]{1,80})"')
_SPAN_TOOL = {"exec": "exec", "http/request": "http", "http/replay": "http",
              "browser/visit": "browser"}
_PROBE_TOOL = {"exec": "exec", "http_request": "http", "http_replay": "http",
               "browser_visit": "browser", "poc_job": "poc"}


def _from_spans(session, arena_id: str) -> dict[tuple, list]:
    """(actor, tool) -> [(start, end, digest, hypothesis)] of the calls that cited one."""
    calls = defaultdict(list)
    for span in session.scalars(select(Span).where(
            Span.arena_id == arena_id, Span.name.in_(list(_SPAN_TOOL)), Span.status == "ok")):
        cited = _HYPOTHESIS.search(span.input_preview or "")
        # A preview cut before the field says nothing; keep it so it blocks a match.
        attrs = json.loads(span.attrs) if span.attrs else {}
        calls[(span.actor, _SPAN_TOOL[span.name])].append(
            (span.started_at, span.ended_at or span.started_at,
             attrs.get("nv.transaction_digest"), cited.group(1) if cited else None))
    return calls


def _by_span(calls: list, step: ResearchStep) -> str | None:
    named = {cited for start, end, digest, cited in calls
             if start <= step.at <= end and (digest is None or digest == step.digest)}
    return named.pop() if len(named) == 1 else None


def _by_probe_order(session, arena_id: str, steps: dict[int, ResearchStep]) -> dict[int, str]:
    found, outstanding = {}, defaultdict(list)
    for event in session.scalars(select(Event).where(Event.lab_id == arena_id, (
            Event.type == ri.HYPOTHESIS_PROBE) | Event.id.in_(select(ResearchStep.id).where(
                ResearchStep.arena_id == arena_id, ResearchStep.basis == "unrecorded")))
            .order_by(Event.id)):
        step = steps.get(event.id)
        if step is None:
            payload = json.loads(event.payload)
            outstanding[(event.actor, _PROBE_TOOL.get(payload.get("action")))].append(
                (event.ts, payload.get("hypothesis_id")))
            continue
        key = (step.actor, step.tool)
        waiting = [probe for probe in outstanding[key] if event.ts - probe[0] <= OUTSTANDING]
        if waiting and len({cited for _, cited in waiting}) == 1:
            found[step.id] = waiting.pop(0)[1]
        outstanding[key] = waiting
    return found


def link_steps(session) -> dict:
    """Append the links found, in batches per arena."""
    counts = {"span": 0, "probe_order": 0, "unrecorded": 0}
    for arena_id in session.scalars(select(ResearchStep.arena_id).where(
            ResearchStep.basis == "unrecorded").distinct()).all():
        steps = {step.id: step for step in session.scalars(select(ResearchStep).where(
            ResearchStep.arena_id == arena_id, ResearchStep.basis == "unrecorded"))}
        calls, ordered = _from_spans(session, arena_id), _by_probe_order(session, arena_id, steps)
        links = []
        for step in steps.values():
            cited, basis = _by_span(calls[(step.actor, step.tool)], step), "span"
            if cited is None:
                cited, basis = ordered.get(step.id), "probe_order"
            if cited is None or projection.find_hypothesis(session, arena_id, cited) is None:
                counts["unrecorded"] += 1
                continue
            counts[basis] += 1
            links.append({"step": step.id, "hypothesis_id": cited, "basis": basis})
        for start in range(0, len(links), BATCH):
            Database._append_event(session, arena_id, ACTOR, projection.LINK_EVENT,
                                   {"links": links[start:start + BATCH]})
        _link_findings(session, arena_id)
    return counts


def _link_findings(session, arena_id: str) -> None:
    """Older findings were reported before their requests had a hypothesis."""
    found = []
    for finding_id in session.scalars(select(Finding.id).where(
            Finding.arena_id == arena_id, Finding.hypothesis_id.is_(None))).all():
        digests = session.scalars(select(FindingEvidence.digest).where(
            FindingEvidence.finding_id == finding_id,
            FindingEvidence.role == "transaction")).all()
        row = session.get(Hypothesis, projection.tested_by(session, arena_id, digests) or 0)
        if row is not None:
            found.append({"finding_id": finding_id, "hypothesis_id": row.key})
    if found:
        Database._append_event(session, arena_id, ACTOR, projection.LINK_EVENT,
                               {"findings": found})


def index_stored(session) -> int:
    """Record stored transactions no event names, so the ledger can list them. The store
    may hold arenas of another database: those have no event here and are left alone."""
    added, known = 0, set(session.scalars(select(Event.lab_id).distinct()))
    for arena_id, digest, manifest in http_transactions.unindexed(
            set(session.execute(select(ResearchStep.arena_id, ResearchStep.digest).where(
                ResearchStep.tool == "http")).tuples())):
        if arena_id not in known:
            continue
        try:
            _, envelope = http_transactions.get(arena_id, digest)
        except http_transactions.HttpTransactionError:
            continue  # unreadable or altered: not evidence, so not listed as such
        request, response = envelope.get("request") or {}, envelope.get("response") or {}
        created = datetime.fromisoformat(manifest["created_at"]).replace(tzinfo=None)
        Database._append_event(session, arena_id, ACTOR, projection.STORED_EVENT, {
            "node": request.get("node"), "method": request.get("method"),
            "path": request.get("path"), "status": response.get("status"),
            "body_bytes": response.get("body_bytes"), "elapsed_ms": manifest.get("elapsed_ms"),
            "transaction_digest": digest, "replay_of": manifest.get("replay_of"),
            "actor": manifest.get("actor"), "at": created.isoformat()})
        added += 1
    return added


def run_once(session) -> dict | None:
    Database.lock(session, "projection")
    if session.get(ProjectionState, NAME) is not None:
        return None
    result = {"stored": index_stored(session), **link_steps(session)}
    session.add(ProjectionState(name=NAME, version=1, events=0, rebuilt_at=db_now()))
    return result
