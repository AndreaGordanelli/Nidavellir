"""RE-01 (ADR-0021): a campaign owns the research; arenas come and go."""
import json
import uuid

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

import api
import campaign_membership
import projection
import research_integrity as ri
from database import Database
from models import Base, CampaignArena, EvalTrial, Event, Finding, Hypothesis
from tests.research_support import active_arena, bind, client, contract, research_mode

ROOT_CAUSE = {"invariant": "only the owner may delete an item", "owner_lifetime": "request",
              "source": "DELETE /api/item/{id}", "sink": "ItemStore.delete",
              "missing_check": "owner comparison", "oracle": "victim item is gone"}


@pytest.fixture(scope="module")
def operator():
    return client("operator")


@pytest.fixture()
def agent():
    return client("agent")


def _campaign(operator, name="Item store"):
    r = operator.post("/research/campaigns", json={"name": name, "product": "itemstore"})
    assert r.status_code == 201, r.text
    return r.json()["campaign_id"]


def _join(operator, campaign, arena):
    return operator.post(f"/research/campaigns/{campaign}/arenas", json={"arena_id": arena})


def _probe(agent, arena, hypothesis):
    return agent.post(f"/arenas/{arena}/exec", json={
        "node": "victim", "command": "id", "hypothesis_id": hypothesis})


def _report(agent, arena, title="Item delete lacks an owner check"):
    return agent.post(f"/arenas/{arena}/findings", json={
        "title": title, "severity": "high", "cwe": "CWE-639", "node": "victim",
        "evidence": "204 on a foreign item", "root_cause": ROOT_CAUSE})


def _destroy(arena):
    db = Database()
    db.update_deployment(arena, status="destroying")
    db.update_deployment(arena, status="destroyed")


def test_research_outlives_the_arena_it_was_done_in(operator, agent):
    """Acceptance: destroy an arena, deploy another in the same campaign, and every
    hypothesis, finding and budget is still there and usable."""
    campaign = _campaign(operator)
    first = active_arena()
    assert _join(operator, campaign, first).status_code == 200
    bind(operator, first, agent)
    research_mode(operator, first)
    open_id = agent.post(f"/arenas/{first}/hypotheses", json=contract(probe_budget=2)).json()["id"]
    done_id = agent.post(f"/arenas/{first}/hypotheses", json=contract()).json()["id"]
    assert agent.post(f"/arenas/{first}/hypotheses/{done_id}/tested", json={
        "contract_id": done_id, "outcome": "refuted"}).status_code == 200
    assert _probe(agent, first, open_id).status_code == 200
    finding = _report(agent, first).json()["finding_id"]
    _destroy(first)

    second = active_arena()
    assert _join(operator, campaign, second).status_code == 200
    bind(operator, second, agent)
    listed = agent.get(f"/arenas/{second}/hypotheses").json()
    assert listed["research_mode"] is True  # nobody had to switch it on again
    assert {h["id"]: (h["status"], h["probes_left"]) for h in listed["hypotheses"]} == {
        open_id: ("open", 1), done_id: ("tested", 0)}
    # The budget continues: one probe left, then refused.
    assert _probe(agent, second, open_id).status_code == 200
    assert _probe(agent, second, open_id).json()["detail"]["code"] == "probe_budget_exhausted"
    # A dead end stays dead, and its id cannot be taken again.
    again = agent.post(f"/arenas/{second}/hypotheses", json=contract(id=done_id))
    assert again.status_code == 409 and "refuted" in again.json()["detail"]["message"]
    assert agent.post(f"/arenas/{second}/hypotheses/{open_id}/tested", json={
        "contract_id": open_id, "outcome": "supported",
        "finding_ids": [finding]}).status_code == 200
    # The earlier finding is what a new report is compared with.
    assert agent.post(f"/arenas/{second}/dedup/lookup", json=ROOT_CAUSE
                      ).json()["related_finding_id"] == finding
    repeat = _report(agent, second, title="Deleting items is not authorised").json()["finding_id"]
    assert Database().finding_events(finding_id=repeat)[0]["payload"]["dedup"][
        "related_finding_id"] == finding
    digest = agent.get(f"/arenas/{second}/digest").json()
    assert digest["hypotheses"]["asserted"] + digest["hypotheses"]["evidenced"] == 2
    # And the operator sees one campaign holding all of it.
    page = operator.get(f"/research/campaigns/{campaign}").json()
    assert {a["arena_id"] for a in page["arenas"]} == {first, second}
    assert [f["research_key"] for f in page["findings"]] == [finding]
    assert page["research"]["hypotheses"] == {
        "open": 0, "tested": 2, "outcomes": {"refuted": 1, "supported": 1}}


def test_an_arena_joins_one_campaign_with_its_records(operator, agent):
    campaign, other = _campaign(operator), _campaign(operator)
    kept, joining = active_arena(), active_arena()
    for arena in (kept, joining):
        bind(operator, arena, agent)
        assert agent.post(f"/arenas/{arena}/hypotheses",
                          json=contract(id="H-1", probe_budget=3)).status_code == 201
    research_mode(operator, joining)
    assert _join(operator, campaign, kept).status_code == 200
    assert _probe(agent, joining, "H-1").status_code == 200
    assert _join(operator, campaign, joining).status_code == 200
    rows = operator.get(f"/research/campaigns/{campaign}/hypotheses").json()["hypotheses"]
    assert {(r["id"], r["arena_id"], r["probes_used"]) for r in rows} == {
        ("H-1", kept, 0), (f"H-1@{joining[:8]}", joining, 1)}
    # From its own arena the short id still means its own hypothesis.
    assert _probe(agent, joining, "H-1").status_code == 200
    assert _probe(agent, kept, f"H-1@{joining[:8]}").status_code == 200
    rows = operator.get(f"/research/campaigns/{campaign}/hypotheses").json()["hypotheses"]
    assert {r["id"]: r["probes_used"] for r in rows} == {"H-1": 0, f"H-1@{joining[:8]}": 3}

    assert _join(operator, campaign, joining).status_code == 200  # a repeat changes nothing
    moved = _join(operator, other, joining)
    assert moved.status_code == 409 and moved.json()["detail"]["code"] == "arena_has_campaign"
    assert _join(agent, other, active_arena()).status_code == 403


def test_another_campaigns_agent_reads_and_spends_nothing(operator, agent):
    mine, theirs = active_arena(), active_arena()
    assert _join(operator, _campaign(operator), mine).status_code == 200
    assert _join(operator, _campaign(operator), theirs).status_code == 200
    stranger = client("agent")
    bind(operator, mine, agent)
    bind(operator, theirs, stranger)
    research_mode(operator, theirs)
    hypothesis = agent.post(f"/arenas/{mine}/hypotheses", json=contract()).json()["id"]
    assert stranger.get(f"/arenas/{mine}/hypotheses").status_code == 403
    assert stranger.get(f"/arenas/{theirs}/hypotheses").json()["hypotheses"] == []
    assert _probe(stranger, theirs, hypothesis).status_code == 404


def test_launch_and_reset_keep_the_campaign(operator, monkeypatch):
    monkeypatch.setattr(api.deploy_lab, "delay", lambda **kw: None)
    campaign = _campaign(operator)
    body = {"instance_id": "re01", "scenario": "container_web_pentest"}
    unknown = operator.post("/deploy", json={**body, "campaign_id": "0" * 32})
    assert unknown.status_code == 422 and unknown.json()["detail"]["code"] == "unknown_campaign"
    launched = operator.post("/deploy", json={**body, "campaign_id": campaign})
    assert launched.status_code == 200, launched.text
    assert Database().campaign_of(launched.json()["instance_id"])["campaign_id"] == campaign


def test_a_grant_older_than_256_binding_events_still_holds(operator, agent):
    """TB-01: bindings were read from the newest 256 events, so a busy arena forgot
    its oldest grants, and would have forgotten a pause just the same."""
    arena = active_arena()
    bind(operator, arena, agent)
    assert operator.post(f"/arenas/{arena}/bindings/{agent.name}/pause").status_code == 200
    for _ in range(150):
        for kind in ("agent_binding_paused", "agent_binding_resumed"):
            Database().record_event(arena, kind, {"agent_name": "someone-else"})
    paused = agent.post(f"/arenas/{arena}/exec", json={"node": "victim", "command": "id"})
    assert paused.status_code == 423
    assert operator.post(f"/arenas/{arena}/bindings/{agent.name}/resume").status_code == 200
    assert agent.get(f"/arenas/{arena}/hypotheses").status_code == 200


# --- import ----------------------------------------------------------------------

def _legacy(session):
    """Records as they were written before campaigns owned research."""
    def add(lab, kind, payload, actor="old-agent"):
        session.add(Event(lab_id=lab, ts=campaign_membership.projection.db_now(), actor=actor,
                          type=kind, payload=json.dumps(payload)))
        session.flush()

    def hypothesis(lab, hid, probes):
        add(lab, ri.HYPOTHESIS_REGISTERED, {"contract": contract(id=hid, probe_budget=5)})
        for _ in range(probes):
            add(lab, ri.HYPOTHESIS_PROBE, {"hypothesis_id": hid, "action": "exec"})

    def finding(lab, fid, lineage):
        add(lab, "finding", {"finding_id": fid, "title": fid, "research_key": fid,
                             "root_cause": {"lineage": lineage, "fingerprint": "f-" + fid}})

    for lab in ("vulnerable-build", "fixed-build"):
        add(lab, ri.MODE_EVENT, {"enabled": True, "lineage": "shop"}, actor="op")
        hypothesis(lab, "H-1", probes=2 if lab == "vulnerable-build" else 1)
    add("fixed-build", ri.HYPOTHESIS_TESTED, {"hypothesis_id": "H-1", "outcome": "refuted"})
    finding("vulnerable-build", "aaaaaaaaaaaa", "program:shop")
    finding("scenario-arena", "bbbbbbbbbbbb", "scenario:web")
    finding("lone-arena", "cccccccccccc", "arena:lone-arena")
    finding("trial-arena", "dddddddddddd", "scenario:web")
    session.add(EvalTrial(id="t", evaluation_id="e", run_id="r", arena_id="trial-arena",
                          seed=0, state="completed", updated_at=projection.db_now()))
    # An operator already keeps a campaign that holds the web finding.
    existing = uuid.uuid4().hex
    add("campaign:" + existing, "research_campaign",
        {"campaign_id": existing, "name": "Web", "product": "Web app"}, actor="op")
    add("campaign:" + existing, "campaign_finding",
        {"campaign_id": existing, "research_key": "bbbbbbbbbbbb"}, actor="op")
    session.commit()
    return existing


def test_import_groups_by_recorded_lineage_and_is_repeatable(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/legacy.db")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        existing = _legacy(session)
        before = projection.event_digest(session)
        result = campaign_membership.prepare(session)
        session.commit()
        assert projection.event_digest(session, up_to_id=before["newest_id"]) == before

        assert [item["arena_id"] for item in result["unassigned"]] == ["lone-arena"]
        joined = result["joined"]
        assert joined["scenario-arena"] == existing  # not a second campaign for the lineage
        assert joined["vulnerable-build"] == joined["fixed-build"] != existing
        assert set(joined) == {"vulnerable-build", "fixed-build", "scenario-arena"}
        rows = {row.key: (row.arena_id, row.status, row.probes_used)
                for row in session.scalars(select(Hypothesis))}
        assert rows == {"H-1": ("vulnerable-build", "open", 2),
                        "H-1@fixed-bu": ("fixed-build", "tested", 1)}
        assert session.get(Finding, "aaaaaaaaaaaa").campaign_id == joined["fixed-build"]
        assert session.get(Finding, "cccccccccccc").campaign_id is None

        after, tables = projection.event_digest(session), projection.digest(session)
        assert campaign_membership.prepare(session) is None
        assert campaign_membership.import_arenas(session)["joined"] == {}
        projection.rebuild(session)
        session.commit()
        assert projection.event_digest(session) == after
        assert projection.digest(session) == tables
        assert len(list(session.scalars(select(CampaignArena)))) == 3


def test_live_rows_equal_a_rebuild_from_the_events(operator, agent):
    """The tables are a projection: what requests wrote is what a replay writes."""
    campaign, arena = _campaign(operator), active_arena()
    bind(operator, arena, agent)
    research_mode(operator, arena)
    hypothesis = agent.post(f"/arenas/{arena}/hypotheses", json=contract()).json()["id"]
    assert _probe(agent, arena, hypothesis).status_code == 200
    assert _report(agent, arena).status_code == 200
    assert _join(operator, campaign, arena).status_code == 200
    with Database()._session() as session:
        live = projection.digest(session)
        projection.rebuild(session)
        assert projection.digest(session) == live
        session.rollback()
