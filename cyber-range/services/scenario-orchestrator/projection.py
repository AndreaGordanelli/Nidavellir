"""Research rows as a projection of the append-only events (ADR-0021, RE-01).

``Database._append_event`` calls :func:`apply` for every event whose type is in
``TYPES``, inside the transaction that appends it, so a row and its event commit
together or not at all. :func:`rebuild` empties the tables and replays the stream
through the same handlers: it is how existing records are imported, it can be
repeated, and it never writes to ``events``.

A handler must depend only on the event and on rows built from earlier events.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from datetime import datetime

from sqlalchemy import delete, select, update

import bindings
import research_integrity as ri
from models import (
    AgentBinding, Campaign, CampaignArena, CampaignSource, CodeFile, Direction, DirectionReceipt, Event,
    Finding, FindingEvidence, Hypothesis, Knowledge, KnowledgeCite, ProjectionState,
    ResearchStep,
)
from timeutil import db_now

NAME = "research"
# Raise it when a handler writes something else for events already recorded: the next
# migration then replays all of them, with services stopped. A handler for a new event
# type needs no replay, because no such event exists yet.
VERSION = 4

CAMPAIGN_SCOPE = "campaign:"
CAMPAIGN_EVENT = "research_campaign"
LINEAGE_EVENT = "campaign_lineage"
ARENA_EVENT = "campaign_arena"
VERIFICATION_EVENT = "finding_verification"
TABLES = (Campaign, CampaignArena, Hypothesis, Finding, AgentBinding, FindingEvidence,
          ResearchStep, Direction, DirectionReceipt, CampaignSource, CodeFile, Knowledge,
          KnowledgeCite)
DIRECTION_EVENT = "direction_sent"
RECEIPT_EVENT = "direction_receipt"
CLOSED_EVENT = "direction_closed"
DIRECTION_STATES = ("sent", "delivered", "acknowledged", "done")
LINK_EVENT = "research_steps_linked"
FAILED_EVENT = "action_failed"
STORED_EVENT = "http_transaction_indexed"
SOURCE_EVENT = "campaign_source"
SOURCE_REMOVED_EVENT = "campaign_source_removed"
CODE_EVENT = "code_lookup"
KNOWLEDGE_EVENT = "knowledge_recorded"
KNOWLEDGE_REVIEW_EVENT = "knowledge_reviewed"
KNOWLEDGE_STATES = ("claim", "confirmed", "rejected", "replaced")


# --- reads shared by handlers and callers ---------------------------------------

def campaign_id_of(session, arena_id: str) -> str | None:
    row = session.get(CampaignArena, arena_id)
    return row.campaign_id if row else None


def scope_of(session, arena_id: str) -> str:
    """The key hypotheses are unique in: the campaign, else the arena alone."""
    return campaign_id_of(session, arena_id) or f"arena:{arena_id}"


def find_hypothesis(session, arena_id: str, cited: str) -> Hypothesis | None:
    """The hypothesis ``cited`` names from this arena.

    An arena's own registration wins: after two arenas that both used ``H-1``
    join one campaign, each keeps meaning its own ``H-1``."""
    own = session.scalar(select(Hypothesis).where(
        Hypothesis.arena_id == arena_id, Hypothesis.contract_id == cited)
        .order_by(Hypothesis.id).limit(1))
    if own is not None:
        return own
    return session.scalar(select(Hypothesis).where(
        Hypothesis.scope == scope_of(session, arena_id), Hypothesis.key == cited))


def _free_key(session, scope: str, contract_id: str, arena_id: str) -> str:
    """The contract id, or ``<id>@<arena>`` when the scope already uses it.
    ``@`` is not valid in a contract id, so the longer form never collides."""
    taken = session.scalar(select(Hypothesis.id).where(
        Hypothesis.scope == scope, Hypothesis.key == contract_id))
    return contract_id if taken is None else f"{contract_id}@{arena_id[:8]}"


def newest_mode(session, lab_id: str, before_id: int | None = None) -> dict | None:
    query = select(Event.payload).where(Event.lab_id == lab_id, Event.type == ri.MODE_EVENT)
    if before_id is not None:
        query = query.where(Event.id < before_id)
    payload = session.scalar(query.order_by(Event.id.desc()).limit(1))
    return json.loads(payload) if payload else None


# --- handlers ---------------------------------------------------------------------

def _campaign(session, event, payload):
    campaign_id = payload.get("campaign_id")
    if event.lab_id != CAMPAIGN_SCOPE + str(campaign_id) or session.get(Campaign, campaign_id):
        return
    session.add(Campaign(
        id=campaign_id, name=payload.get("name") or "", product=payload.get("product") or "",
        note=payload.get("note"), lineage=payload.get("lineage"), research_mode=0,
        created_by=event.actor, created_at=event.ts))


def _lineage(session, event, payload):
    campaign = session.get(Campaign, event.lab_id.removeprefix(CAMPAIGN_SCOPE))
    if campaign is not None:
        campaign.lineage = payload.get("lineage")


def _mode(session, event, payload):
    campaign_id = (event.lab_id.removeprefix(CAMPAIGN_SCOPE)
                   if event.lab_id.startswith(CAMPAIGN_SCOPE)
                   else campaign_id_of(session, event.lab_id))
    campaign = session.get(Campaign, campaign_id) if campaign_id else None
    if campaign is not None:
        campaign.research_mode = int(payload.get("enabled") is True)


def _arena(session, event, payload):
    arena_id = payload.get("arena_id")
    campaign = session.get(Campaign, event.lab_id.removeprefix(CAMPAIGN_SCOPE))
    if not arena_id or campaign is None or session.get(CampaignArena, arena_id):
        return
    session.add(CampaignArena(arena_id=arena_id, campaign_id=campaign.id,
                              source=payload.get("source") or "operator",
                              joined_by=event.actor, joined_at=event.ts))
    # Joining can turn the research gate on, never off: an arena that required
    # hypotheses must not lose that by entering a campaign that did not.
    if (newest_mode(session, arena_id, event.id) or {}).get("enabled") is True:
        campaign.research_mode = 1
    for row in session.scalars(select(Hypothesis).where(
            Hypothesis.arena_id == arena_id, Hypothesis.campaign_id.is_(None))
            .order_by(Hypothesis.id)).all():
        row.key = _free_key(session, campaign.id, row.contract_id, arena_id)
        row.scope = row.campaign_id = campaign.id
        session.flush()
    for table in (Finding, ResearchStep, Direction):
        session.execute(update(table).where(table.arena_id == arena_id)
                        .values(campaign_id=campaign.id))


def _registered(session, event, payload):
    contract = payload.get("contract") or {}
    contract_id = contract.get("id")
    if not contract_id or session.scalar(select(Hypothesis.id).where(
            Hypothesis.arena_id == event.lab_id, Hypothesis.contract_id == contract_id)):
        return
    scope = scope_of(session, event.lab_id)
    session.add(Hypothesis(
        id=event.id, scope=scope, key=_free_key(session, scope, contract_id, event.lab_id),
        campaign_id=campaign_id_of(session, event.lab_id), arena_id=event.lab_id,
        contract_id=contract_id, contract=json.dumps(contract, sort_keys=True),
        contract_digest=payload.get("contract_digest"), source=contract.get("source"),
        status="open", probe_budget=int(contract.get("probe_budget") or 0), probes_used=0,
        registered_by=event.actor, registered_at=event.ts))


def _probe(session, event, payload):
    row = find_hypothesis(session, event.lab_id, payload.get("hypothesis_id"))
    if row is not None:
        # In SQL, not in Python: correct even if two writers got this far.
        session.execute(update(Hypothesis).where(Hypothesis.id == row.id)
                        .values(probes_used=Hypothesis.probes_used + 1))


def _tested(session, event, payload):
    row = find_hypothesis(session, event.lab_id, payload.get("hypothesis_id"))
    if row is not None and row.status == "open":
        row.status, row.outcome, row.note = "tested", payload.get("outcome"), payload.get("note")
        row.tested_by, row.tested_at = event.actor, event.ts
        # Closing it with a finding says which hypothesis the finding answers.
        for finding_id in payload.get("finding_ids") or []:
            finding = session.get(Finding, finding_id)
            if finding is not None and finding.hypothesis_id is None and (
                    row.campaign_id or row.arena_id) == (finding.campaign_id or finding.arena_id):
                finding.hypothesis_id = row.id


def _finding(session, event, payload):
    finding_id = payload.get("finding_id")
    if not finding_id or session.get(Finding, finding_id):
        return
    root = payload.get("root_cause") or {}
    session.add(Finding(
        id=finding_id, event_id=event.id, arena_id=event.lab_id,
        campaign_id=campaign_id_of(session, event.lab_id),
        research_key=payload.get("research_key") or finding_id, title=payload.get("title"),
        cwe=payload.get("cwe"), severity=payload.get("severity"), actor=event.actor,
        manual=int(bool(payload.get("manual"))), lineage=root.get("lineage"),
        fingerprint=root.get("fingerprint"),
        relation=(payload.get("dedup") or {}).get("relation"), reported_at=event.ts,
        hypothesis_id=_finding_hypothesis(session, event.lab_id, payload)))
    for ref in payload.get("http_transactions") or []:
        _cite(session, finding_id, event.lab_id, ref.get("digest"), "transaction")
    for ref in payload.get("evidence_artifacts") or []:
        _cite(session, finding_id, event.lab_id, ref.get("digest"), "artifact")
    _cite_causality(session, finding_id, event.lab_id, payload.get("causality"))


def _verification(session, event, payload):
    row = session.get(Finding, payload.get("finding_id") or "")
    if row is not None and row.arena_id == event.lab_id and payload.get("verdict"):
        row.operator_verdict = payload["verdict"]
        _cite(session, row.id, event.lab_id, payload.get("evidence_digest"), "verification")
        _cite_causality(session, row.id, event.lab_id, payload.get("causality"))


def _finding_hypothesis(session, arena_id, payload) -> int | None:
    """The hypothesis a report names, else the only one its cited requests tested."""
    if payload.get("hypothesis_id"):
        row = find_hypothesis(session, arena_id, payload["hypothesis_id"])
        return row.id if row else None
    return tested_by(session, arena_id, [
        ref.get("digest") for ref in payload.get("http_transactions") or []])


def tested_by(session, arena_id, digests) -> int | None:
    """The one hypothesis these transactions tested; None when there are several."""
    if not digests:
        return None
    tested = set(session.scalars(select(ResearchStep.hypothesis_id).where(
        ResearchStep.arena_id == arena_id, ResearchStep.digest.in_(digests),
        ResearchStep.hypothesis_id.is_not(None))))
    return tested.pop() if len(tested) == 1 else None


def _cite(session, finding_id, arena_id, digest, role):
    if digest and session.get(FindingEvidence, (finding_id, digest, role)) is None:
        session.add(FindingEvidence(finding_id=finding_id, digest=digest, role=role,
                                    arena_id=arena_id))


def _cite_causality(session, finding_id, arena_id, causality):
    for name, ref in ri.causality_refs(causality or {}):
        _cite(session, finding_id, ref.get("arena_id") or arena_id, ref.get("evidence_digest"),
              name)


def _known(session, kind, *key):
    """What a step refers to: its hypothesis, whether its actor held a binding, its
    campaign. A replay keeps the answers until an event can change them (``rebuild``)."""
    kept = session.info.get("replay")
    if kept is not None and (kind, key) in kept:
        return kept[kind, key]
    if kind == "hypothesis":
        row = find_hypothesis(session, *key)
        found = row.id if row else None
    elif kind == "bound":
        found = session.get(AgentBinding, key) is not None
    else:
        found = campaign_id_of(session, *key)
    if kept is not None:
        kept[kind, key] = found
    return found


def _step(tool, fields):
    """A handler that writes one step; ``fields(payload)`` gives its own columns."""
    def handler(session, event, payload):
        cited = payload.get("hypothesis_id")
        tested = _known(session, "hypothesis", event.lab_id, cited) if cited else None
        bound = _known(session, "bound", event.lab_id, event.actor)
        values = {"result": "ok", "node": payload.get("node"), **fields(payload)}
        session.add(ResearchStep(**{
            "id": event.id, "arena_id": event.lab_id,
            "campaign_id": _known(session, "campaign", event.lab_id),
            "hypothesis_id": tested,
            "basis": "cited" if tested else "none" if "hypothesis_id" in payload else "unrecorded",
            "actor": event.actor, "actor_kind": "agent" if bound else "human",
            "tool": tool, "at": event.ts, **values}))
    return handler


# A segment that names one record: a number, a UUID, or a long token with a digit in it.
_ID_SEGMENT = re.compile(r"\d+|[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
                         r"|(?=[^/]*\d)[0-9a-fA-F]{8,}|(?=[^/]*\d)[A-Za-z0-9_-]{20,}")


def route_of(path: str | None) -> str | None:
    """``/api/item/42`` and ``/api/item/43`` are one route, ``/api/item/{id}``."""
    if path is None:
        return None
    return "/".join("{id}" if _ID_SEGMENT.fullmatch(part) else part for part in path.split("/"))


def _http(p):
    return {"method": p.get("method"), "target": p.get("path"), "route": route_of(p.get("path")),
            "account": p.get("account"), "status": p.get("status"),
            "response_bytes": p.get("body_bytes"), "elapsed_ms": p.get("elapsed_ms"),
            "digest": p.get("transaction_digest"), "replay_of": p.get("replay_of")}


def _stored(session, event, payload):
    """A stored transaction no event recorded, found by the import. Its own actor and
    time come from its manifest."""
    _step("http", _http)(session, event, payload)
    session.flush()
    row = session.get(ResearchStep, event.id)
    row.actor = payload.get("actor") or event.actor
    row.at = datetime.fromisoformat(payload["at"]) if payload.get("at") else event.ts
    row.actor_kind = "agent" if session.get(
        AgentBinding, (event.lab_id, row.actor)) is not None else "human"


def _source(session, event, payload):
    campaign_id = event.lab_id.removeprefix(CAMPAIGN_SCOPE)
    _source_removed(session, event, payload)
    session.add(CampaignSource(
        id=event.id, campaign_id=campaign_id, name=payload["name"],
        checkout=payload["checkout"], commit_sha=payload["commit"],
        requested_ref=payload["requested_ref"], files=payload["files"],
        rule_pack=payload.get("rule_pack"), current=1, pinned_by=event.actor,
        pinned_at=event.ts))
    # The pin looked up every cited path at the new commit, so this needs no repository.
    blobs = payload.get("cited") or {}
    for cite in session.scalars(select(KnowledgeCite).join(
            Knowledge, Knowledge.id == KnowledgeCite.knowledge_id).where(
            Knowledge.campaign_id == campaign_id, KnowledgeCite.source == payload["name"])):
        stale = int(blobs.get(cite.path) != cite.blob)
        if stale != cite.stale:
            cite.stale, cite.stale_since = stale, event.ts if stale else None


def _knowledge(session, event, payload):
    human = payload["author_kind"] == "human"
    cites = payload["cites"]
    session.add(Knowledge(
        id=event.id, campaign_id=event.lab_id.removeprefix(CAMPAIGN_SCOPE), kind=payload["kind"],
        state="confirmed" if human else "claim", title=payload["title"], body=payload["body"],
        search_text="\n".join([payload["title"], payload["body"], payload["source_file"] or "",
                               *[f"{cite['path']} {cite['symbol'] or ''}" for cite in cites]]),
        digest=payload["digest"], author=event.actor, author_kind=payload["author_kind"],
        arena_id=payload["arena_id"], hypothesis_id=payload["hypothesis_row"],
        steps=json.dumps(payload["steps"]), source_file=payload["source_file"],
        source_heading=payload["source_heading"], recorded_at=event.ts,
        reviewed_by=event.actor if human else None, reviewed_at=event.ts if human else None))
    for position, cite in enumerate(cites):
        session.add(KnowledgeCite(
            knowledge_id=event.id, position=position, source=cite["source"], path=cite["path"],
            commit_sha=cite["commit"], blob=cite["blob"], start_line=cite["start"],
            end_line=cite["end"], symbol=cite["symbol"], stale=int(cite["stale"]),
            stale_since=event.ts if cite["stale"] else None))
    old = session.get(Knowledge, payload["replaces"]) if payload["replaces"] else None
    if old is not None:
        old.state, old.replaced_by = "replaced", event.id


def _knowledge_reviewed(session, event, payload):
    row = session.get(Knowledge, payload["id"])
    if row is not None:
        row.state, row.review_note = payload["state"], payload.get("note")
        row.reviewed_by, row.reviewed_at = event.actor, event.ts


def _source_removed(session, event, payload):
    session.execute(update(CampaignSource).where(
        CampaignSource.campaign_id == event.lab_id.removeprefix(CAMPAIGN_SCOPE),
        CampaignSource.name == payload["name"]).values(current=0))


def _code(session, event, payload):
    """A lookup in the campaign's source: a step, and for a file read a mark on the map.
    An operator reads from the campaign itself, so such a step has no arena."""
    campaign_id, cited = payload.get("campaign_id"), payload.get("hypothesis_id")
    if not campaign_id:
        return
    if event.lab_id.startswith(CAMPAIGN_SCOPE):
        kind = "human"
        tested = session.scalar(select(Hypothesis.id).where(
            Hypothesis.scope == campaign_id, Hypothesis.key == cited)) if cited else None
    else:
        kind = "agent" if _known(session, "bound", event.lab_id, event.actor) else "human"
        tested = _known(session, "hypothesis", event.lab_id, cited) if cited else None
    target = payload.get("query") if "query" in payload else payload.get("path") or "/"
    if payload.get("start"):
        target = f"{target}:{payload['start']}-{payload['end']}"
    session.add(ResearchStep(
        id=event.id, arena_id=event.lab_id, campaign_id=campaign_id, hypothesis_id=tested,
        basis="cited" if tested else "none", actor=event.actor, actor_kind=kind, tool="code",
        node=payload["source"], method=payload["op"], target=target[:512], result="ok",
        at=event.ts))
    if payload.get("kind") != "file":
        return
    key = (campaign_id, payload["source"], payload["path"])
    row = session.get(CodeFile, key)
    if row is None:
        row = CodeFile(campaign_id=key[0], source=key[1], path=key[2], blob="", ranges="[]",
                       by_agent=0, by_human=0)
        session.add(row)
    # Lines of another version of the file say nothing about this one.
    seen = json.loads(row.ranges) if row.blob == payload["blob"] else []
    if payload["end"] >= payload["start"]:
        seen.append([payload["start"], payload["end"]])
    merged: list[list[int]] = []
    for start, end in sorted(seen):
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    row.blob, row.commit_sha, row.ranges = payload["blob"], payload["commit"], json.dumps(merged)
    row.total_lines, row.last_actor, row.last_at = payload["total_lines"], event.actor, event.ts
    row.by_agent, row.by_human = (int(row.by_agent or kind == "agent"),
                                  int(row.by_human or kind == "human"))


def _exec(p):
    code = p.get("exit_code")
    return {"target": (p.get("command") or "")[:512], "status": code,
            "result": "ok" if code in (0, None) else "failed", "digest": p.get("output_sha256")}


def _failed(session, event, payload):
    tool = payload.get("tool") or "http"
    _step(tool, lambda p: {
        "account": p.get("account"),
        "route": route_of(p.get("target")) if tool == "http" else None,
        "method": p.get("method"), "target": p.get("target"), "result": "failed"})(
        session, event, payload)


def _poc_finished(session, event, payload):
    session.execute(update(ResearchStep).where(
        ResearchStep.arena_id == event.lab_id, ResearchStep.job_id == payload.get("job_id"))
        .values(result="ok" if payload.get("state") == "succeeded" else "failed",
                status=payload.get("exit_code")))


def _linked(session, event, payload):
    """Steps given their hypothesis after the fact: by an operator, or by the import
    from older records (``basis`` says how)."""
    links = payload.get("links") or []
    steps = {step.id: step for step in session.scalars(select(ResearchStep).where(
        ResearchStep.id.in_([link.get("step") for link in links]),
        ResearchStep.arena_id == event.lab_id))} if links else {}
    rows = {cited: find_hypothesis(session, event.lab_id, cited)
            for cited in {link.get("hypothesis_id") for link in links}}
    for link in links:
        row, step = rows[link.get("hypothesis_id")], steps.get(link.get("step"))
        if row is not None and step is not None:
            step.hypothesis_id, step.basis = row.id, link.get("basis") or "linked"
    for link in payload.get("findings") or []:
        row = find_hypothesis(session, event.lab_id, link.get("hypothesis_id"))
        finding = session.get(Finding, link.get("finding_id") or "")
        if row is not None and finding is not None and finding.arena_id == event.lab_id:
            finding.hypothesis_id = row.id


def _direction(session, event, payload):
    campaign_wide = event.lab_id.startswith(CAMPAIGN_SCOPE)
    campaign_id = (event.lab_id.removeprefix(CAMPAIGN_SCOPE) if campaign_wide
                   else campaign_id_of(session, event.lab_id))
    row = Direction(
        id=event.id, campaign_id=campaign_id, arena_id=None if campaign_wide else event.lab_id,
        agent=payload.get("agent"), author=event.actor, author_kind=payload["author_kind"],
        kind=payload["kind"], text=payload["text"], hypothesis_id=payload.get("hypothesis_row"),
        step_id=payload.get("step_id"), reply_to=payload.get("reply_to"), state="sent",
        sent_at=event.ts)
    if row.kind == "focus":  # there is one current focus; the new one replaces it
        for old in session.scalars(select(Direction).where(
                Direction.kind == "focus", Direction.state != "done",
                Direction.campaign_id.is_not_distinct_from(row.campaign_id),
                Direction.arena_id.is_not_distinct_from(row.arena_id),
                Direction.agent.is_not_distinct_from(row.agent))):
            _close(old, event)
    asked = session.get(Direction, row.reply_to) if row.reply_to else None
    if asked is not None:
        _close(asked, event)
    session.add(row)


def _close(row, event):
    row.state, row.closed_by, row.closed_at = "done", event.actor, event.ts


def _receipt(session, event, payload):
    for direction_id in payload["ids"]:
        row = session.get(Direction, direction_id)
        if row is None:
            continue
        receipt = session.get(DirectionReceipt, (direction_id, event.actor))
        if receipt is None:
            receipt = DirectionReceipt(direction_id=direction_id, agent=event.actor,
                                       state="delivered", delivered_at=event.ts)
            session.add(receipt)
        order = DIRECTION_STATES.index
        receipt.state = max(receipt.state, payload["state"], key=order)
        receipt.reply = payload.get("reply") or receipt.reply
        receipt.updated_at = event.ts
        if payload["state"] == "done":
            _close(row, event)
        else:
            row.state = max(row.state, payload["state"], key=order)


def _direction_closed(session, event, payload):
    row = session.get(Direction, payload["id"])
    if row is not None:
        _close(row, event)


def _granted(session, event, payload):
    name = payload.get("agent_name")
    if not name:
        return
    row = session.get(AgentBinding, (event.lab_id, name))
    if row is None:
        row = AgentBinding(arena_id=event.lab_id, agent_name=name)
        session.add(row)
    row.grant_event_id, row.granted_at = event.id, event.ts
    row.grant_payload = json.dumps(payload, sort_keys=True)
    row.paused = row.revoked = 0


def _binding_flag(**values):
    def handler(session, event, payload):
        row = session.get(AgentBinding, (event.lab_id, payload.get("agent_name") or ""))
        if row is not None:
            for name, value in values.items():
                setattr(row, name, value)
    return handler


HANDLERS = {
    CAMPAIGN_EVENT: _campaign,
    LINEAGE_EVENT: _lineage,
    ARENA_EVENT: _arena,
    ri.MODE_EVENT: _mode,
    ri.HYPOTHESIS_REGISTERED: _registered,
    ri.HYPOTHESIS_PROBE: _probe,
    ri.HYPOTHESIS_TESTED: _tested,
    ri.FINDING_EVENT: _finding,
    VERIFICATION_EVENT: _verification,
    "http_request": _step("http", _http),
    STORED_EVENT: _stored,
    "agent_exec": _step("exec", _exec),
    "browser_visit": _step("browser", lambda p: {
        "method": "GET", "target": p.get("path"), "response_bytes": p.get("dom_bytes"),
        "digest": p.get("dom_sha256")}),
    "file_upload": _step("file", lambda p: {
        "method": "upload", "target": p.get("path"), "digest": p.get("digest")}),
    "file_download": _step("file", lambda p: {
        "method": "download", "target": p.get("path"), "digest": p.get("digest")}),
    "poc_job_submitted": _step("poc", lambda p: {
        "node": p.get("target_node"), "result": "running", "digest": p.get("input_digest"),
        "job_id": p.get("job_id")}),
    "poc_job_finished": _poc_finished,
    FAILED_EVENT: _failed,
    LINK_EVENT: _linked,
    SOURCE_EVENT: _source,
    SOURCE_REMOVED_EVENT: _source_removed,
    CODE_EVENT: _code,
    KNOWLEDGE_EVENT: _knowledge,
    KNOWLEDGE_REVIEW_EVENT: _knowledge_reviewed,
    DIRECTION_EVENT: _direction,
    RECEIPT_EVENT: _receipt,
    CLOSED_EVENT: _direction_closed,
    bindings.BINDING_GRANT: _granted,
    bindings.BINDING_REVOKE: _binding_flag(revoked=1, paused=0),
    bindings.BINDING_PAUSE: _binding_flag(paused=1),
    bindings.BINDING_RESUME: _binding_flag(paused=0),
}
TYPES = frozenset(HANDLERS)


def apply(session, event: Event) -> None:
    """Project one flushed event. The caller owns the transaction."""
    payload = json.loads(event.payload) if event.payload else {}
    if isinstance(payload, dict):
        HANDLERS[event.type](session, event, payload)


# --- rebuild ------------------------------------------------------------------------

# Event types that change neither memberships nor bindings, so a replay may keep what
# it looked up. Any type not listed here drops it.
_KEEPS_NAMES = frozenset({
    "http_request", "agent_exec", "browser_visit", "file_upload", "file_download",
    "poc_job_submitted", "poc_job_finished", STORED_EVENT, FAILED_EVENT, LINK_EVENT,
    CODE_EVENT, "finding", VERIFICATION_EVENT, ri.HYPOTHESIS_REGISTERED, ri.HYPOTHESIS_TESTED})


def rebuild(session) -> int:
    """Replay every projected event, oldest first, into empty tables."""
    if session.bind.dialect.name == "postgresql":
        # Writers of these tables wait; their events are applied after the replay.
        names = ", ".join(table.__tablename__ for table in TABLES)
        session.connection().exec_driver_sql(f"LOCK TABLE {names} IN EXCLUSIVE MODE")
    for table in TABLES:
        session.execute(delete(table))
    session.expire_all()
    count = 0
    # Probes are most of the stream. No handler reads their count, so they are added
    # up here and written once; what a citation names is kept until that can change.
    named = session.info["replay"] = {}
    probes: Counter = Counter()
    query = select(Event).where(Event.type.in_(sorted(TYPES))).order_by(Event.id)
    for event in session.scalars(query.execution_options(yield_per=1000)):
        count += 1
        if event.type == ri.HYPOTHESIS_PROBE:
            probes[_known(session, "hypothesis", event.lab_id,
                          json.loads(event.payload).get("hypothesis_id"))] += 1
            continue
        apply(session, event)
        if event.type not in _KEEPS_NAMES:
            named.clear()
        elif event.type == ri.HYPOTHESIS_REGISTERED:  # may answer an unknown citation, or
            row = session.get(Hypothesis, event.id)   # take one over from the campaign
            for key in [k for k in named if row and k[0] == "hypothesis"
                        and k[1][1] in (row.contract_id, row.key)]:
                del named[key]
    del session.info["replay"]
    for hypothesis_id, used in probes.items():
        session.execute(update(Hypothesis).where(Hypothesis.id == hypothesis_id)
                        .values(probes_used=used))
    state = session.get(ProjectionState, NAME)
    if state is None:
        state = ProjectionState(name=NAME)
        session.add(state)
    state.version, state.events, state.rebuilt_at = VERSION, count, db_now()
    session.flush()
    return count


def digest(session) -> dict:
    """Row counts and a digest per table, to compare two rebuilds or two hosts."""
    result = {}
    for table in TABLES:
        columns = table.__table__.columns
        sha, count = hashlib.sha256(), 0
        for row in session.execute(select(table.__table__).order_by(
                *table.__table__.primary_key.columns)):
            sha.update(json.dumps([str(row._mapping[c]) for c in columns]).encode() + b"\n")
            count += 1
        result[table.__tablename__] = {"rows": count, "sha256": sha.hexdigest()}
    return result


def event_digest(session, up_to_id: int | None = None) -> dict:
    """Count and digest of recorded events, to prove an import changed none."""
    query = select(Event).order_by(Event.id)
    if up_to_id is not None:
        query = query.where(Event.id <= up_to_id)
    sha, count, newest = hashlib.sha256(), 0, 0
    for event in session.scalars(query.execution_options(yield_per=1000)):
        sha.update(json.dumps([event.id, event.lab_id, str(event.ts), event.actor,
                               event.type, event.payload]).encode() + b"\n")
        count, newest = count + 1, event.id
    return {"events": count, "newest_id": newest, "sha256": sha.hexdigest()}

