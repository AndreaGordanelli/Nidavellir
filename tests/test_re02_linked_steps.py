"""RE-02 (ADR-0022): every action is a step linked to its hypothesis and output."""
import json
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

import campaign_membership
import config
import http_actions
import http_transactions
import projection
import research_integrity as ri
from models import Base, Event, Finding, ResearchStep, Span
from tests.research_support import active_arena, bind, client, contract, research_mode


@pytest.fixture()
def lab(monkeypatch):
    """An arena in research mode whose target answers 403 to /admin and 200 to the rest."""
    def answer(_record, request, _principal):
        if request.path == "/down":
            return {"success": False, "error": "connection refused"}
        return {"success": True, "status": 403 if request.path == "/admin" else 200,
                "body": request.path, "body_bytes": len(request.path), "truncated": False}
    monkeypatch.setattr(http_actions, "run_arena_http", answer)
    operator, agent = client("operator"), client("agent")
    arena = active_arena()
    bind(operator, arena, agent)
    research_mode(operator, arena)
    return operator, agent, arena


def _hypothesis(agent, arena, **fields):
    return agent.post(f"/arenas/{arena}/hypotheses", json=contract(**fields)).json()["id"]


def _send(who, arena, path, hypothesis=None):
    return who.post(f"/arenas/{arena}/http/request", json={
        "node": "victim", "path": path, "hypothesis_id": hypothesis})


def test_a_finding_leads_to_its_hypothesis_and_every_step(lab):
    """Acceptance: from any finding, its hypothesis and each step in one query."""
    operator, agent, arena = lab
    tested, other = _hypothesis(agent, arena, probe_budget=5), _hypothesis(agent, arena)
    cited = _send(agent, arena, "/admin", tested).json()["transaction_digest"]
    assert _send(agent, arena, "/down", tested).status_code == 502
    agent.post(f"/arenas/{arena}/exec", json={"node": "victim", "command": "id",
                                              "hypothesis_id": tested})
    _send(agent, arena, "/elsewhere", other)
    body = {"title": "t", "severity": "low", "cwe": "CWE-284", "node": "victim",
            "transaction_digests": [cited],
            "root_cause": {"invariant": "i", "owner_lifetime": "o", "source": "s", "sink": "k",
                           "missing_check": "m", "oracle": "x"}}
    # The report names no hypothesis: its one cited request says which it was.
    finding = agent.post(f"/arenas/{arena}/findings", json=body).json()["finding_id"]
    trace = operator.get(f"/findings/{finding}/trace").json()
    assert trace["hypothesis"]["id"] == tested and trace["hypothesis"]["probes_used"] == 3
    assert [(s["tool"], s["target"], s["result"], s["status"]) for s in trace["steps"]] == [
        ("http", "/admin", "ok", 403), ("http", "/down", "failed", None), ("exec", "id", "ok", 0)]
    assert all(s["actor"] == agent.name and s["actor_kind"] == "agent" and s["arena_id"] == arena
               and s["hypothesis_id"] == tested for s in trace["steps"])
    assert trace["steps"][0]["digest"] == cited and trace["steps"][2]["digest"]
    assert agent.get(f"/findings/{finding}/trace").status_code == 403
    assert operator.get("/findings/000000000000/trace").status_code == 404


def test_closing_a_hypothesis_links_the_finding_it_names(lab):
    operator, agent, arena = lab
    hypothesis = _hypothesis(agent, arena)
    finding = operator.post(f"/arenas/{arena}/findings/manual", json={
        "title": "t", "severity": "low", "root_cause": {
            "invariant": "i", "owner_lifetime": "o", "source": "s", "sink": "k",
            "missing_check": "m", "oracle": "x"}}).json()["finding_id"]
    assert operator.get(f"/findings/{finding}/trace").json()["hypothesis"] is None
    agent.post(f"/arenas/{arena}/hypotheses/{hypothesis}/tested", json={
        "contract_id": hypothesis, "outcome": "supported", "finding_ids": [finding]})
    assert operator.get(f"/findings/{finding}/trace").json()["hypothesis"]["id"] == hypothesis


def test_ledger_filters(lab):
    operator, agent, arena = lab
    hypothesis = _hypothesis(agent, arena, probe_budget=5)
    for path in ("/admin", "/items/1", "/items_1", "/down"):
        _send(agent, arena, path, hypothesis)
    _send(operator, arena, "/items/2")

    def targets(**params):
        page = operator.get(f"/arenas/{arena}/http/transactions", params=params).json()
        assert page["total"] == len(page["transactions"])
        return [row["target"] for row in page["transactions"]]
    assert targets() == ["/items/2", "/down", "/items_1", "/items/1", "/admin"]
    assert targets(hypothesis_id=hypothesis, target="items") == ["/items_1", "/items/1"]
    assert targets(target="items_") == ["/items_1"]  # a wildcard is a character here
    assert targets(status="4xx") == targets(status="403") == ["/admin"]
    assert targets(result="failed") == ["/down"]
    assert targets(actor_kind="human") == targets(unlinked=True) == ["/items/2"]
    assert targets(hypothesis_id="H-unknown") == []
    unnamed = operator.get(f"/arenas/{arena}/http/transactions",
                           params={"unlinked": True}).json()["transactions"][0]
    assert unnamed["hypothesis_basis"] == "none" and "no hypothesis" in unnamed["hypothesis_note"]
    # An operator's typo is refused, not recorded as an unlinked action.
    assert _send(operator, arena, "/x", "H-typo").status_code == 404


# --- records written before actions kept their hypothesis ---------------------------


def test_older_steps_are_linked_only_when_a_record_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "HTTP_TRANSACTIONS_DIR", tmp_path / "tx")
    engine = create_engine(f"sqlite:///{tmp_path}/old.db")
    Base.metadata.create_all(engine)
    clock = projection.db_now()
    lab, agent = "old-arena", "old-agent"

    def add(session, kind, payload, seconds):
        event = Event(lab_id=lab, ts=clock + timedelta(seconds=seconds), actor=agent, type=kind,
                      payload=json.dumps(payload))
        session.add(event)
        session.flush()
        return event.id

    def probe(session, hypothesis, seconds):
        add(session, ri.HYPOTHESIS_PROBE, {"hypothesis_id": hypothesis,
                                           "action": "http_request"}, seconds)

    def sent(session, path, seconds):
        return add(session, "http_request", {"node": "v", "method": "GET", "path": path,
                                             "transaction_digest": f"sha256:{path}"}, seconds)

    with Session(engine) as session:
        for name in ("H-1", "H-2"):
            add(session, ri.HYPOTHESIS_REGISTERED,
                {"contract": contract(id=name, probe_budget=50)}, 0)
        probe(session, "H-1", 10)
        in_order = sent(session, "/in-order", 11)
        # Two calls in flight for two hypotheses: either could be either's.
        probe(session, "H-1", 20)
        probe(session, "H-2", 20)
        unclear = [sent(session, "/a", 21), sent(session, "/b", 22)]
        # The same, but the call's own span says which.
        probe(session, "H-2", 700)
        probe(session, "H-1", 700)
        stated = sent(session, "/stated", 701)
        session.add(Span(
            span_id="s", trace_id="t", arena_id=lab, actor=agent, actor_kind="agent", kind="tool",
            name="http/request", started_at=clock + timedelta(seconds=700),
            ended_at=clock + timedelta(seconds=702), status="ok", visibility="agent",
            input_preview='{"hypothesis_id":"H-2","path":"/stated"}',
            attrs='{"nv.transaction_digest":"sha256:/stated"}'))
        # The probe of a call that failed an hour ago does not claim a later call.
        probe(session, "H-2", 2000)
        late = sent(session, "/late", 6000)
        for name, path in (("f1", "/in-order"), ("f2", "/a")):
            add(session, "finding", {"finding_id": name, "title": name, "http_transactions": [
                {"digest": f"sha256:{path}"}]}, 6001)
        stored = http_transactions.record(lab, request={"node": "v", "method": "PUT",
                                                        "path": "/only-on-disk"},
                                          response={"status": 204, "body_bytes": 0}, actor=agent)
        # The store can be shared with another database, whose arenas have no event here.
        http_transactions.record("of-another-database", request={"path": "/x"},
                                 response={"status": 200}, actor=agent)
        session.commit()
        before = projection.event_digest(session)

        result = campaign_membership.prepare(session)
        session.commit()
        assert result["steps"] == {"stored": 1, "span": 1, "probe_order": 1, "unrecorded": 4}
        assert projection.event_digest(session, up_to_id=before["newest_id"]) == before
        steps = {row.id: (row.hypothesis_id and row.basis) for row in session.scalars(
            select(ResearchStep))}
        assert steps[in_order] == "probe_order" and steps[stated] == "span"
        assert [steps[i] for i in (*unclear, late)] == [None, None, None]
        assert session.get(ResearchStep, late).basis == "unrecorded"
        disk = session.scalar(select(ResearchStep).where(
            ResearchStep.digest == stored["digest"]))
        assert (disk.method, disk.target, disk.status, disk.actor) == (
            "PUT", "/only-on-disk", 204, agent)

        # So does a finding that cites one of them, and only that one.
        answers = {row.id: row.hypothesis_id for row in session.scalars(select(Finding))}
        assert answers == {"f1": session.get(ResearchStep, in_order).hypothesis_id, "f2": None}

        tables, events = projection.digest(session), projection.event_digest(session)
        assert campaign_membership.prepare(session) is None
        projection.rebuild(session)
        assert projection.digest(session) == tables and projection.event_digest(session) == events
