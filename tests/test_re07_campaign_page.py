"""RE-07: one answer says where a campaign stands and what waits for the operator."""
from datetime import timedelta

from sqlalchemy import update

from database import Database
from models import Deployment
from tests.research_support import active_arena, bind, client, contract
from tests.test_re04_code_workspace import _pin, lab, sources  # noqa: F401
from timeutil import db_now


def _get(operator, campaign, path="overview", **params):
    r = operator.get(f"/research/campaigns/{campaign}/{path}", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _waits(operator, campaign):
    return {item["kind"]: item for item in _get(operator, campaign)["now"]["waiting"]}


def test_what_waits_appears_and_goes_when_it_is_handled(lab):  # noqa: F811
    operator, agent, arena, campaign = lab
    assert set(_waits(operator, campaign)) == {"no_focus", "no_source"}
    agent.post(f"/arenas/{arena}/hypotheses", json=contract(id="H-1", probe_budget=1))
    operator.post(f"/arenas/{arena}/research-mode", json={"enabled": True, "reason": "test"})
    assert agent.post(f"/arenas/{arena}/exec", json={
        "node": "victim", "command": "id", "hypothesis_id": "H-1"}).status_code == 200
    operator.post(f"/arenas/{arena}/research-mode", json={"enabled": False, "reason": "test"})
    question = agent.post(f"/arenas/{arena}/directions/ask", json={"text": "Is /admin in scope?"})
    assert question.status_code == 201, question.text
    finding = agent.post(f"/arenas/{arena}/findings", json={
        "title": "Delete by anyone", "cwe": "CWE-862", "hypothesis_id": "H-1"})
    assert finding.status_code == 200, finding.text
    finding = finding.json()["finding_id"]
    entry = agent.post(f"/arenas/{arena}/knowledge", json={
        "kind": "fact", "title": "Ids are sequential", "text": "x"}).json()["ref"]
    agent.post(f"/arenas/{arena}/findings/drafts", json={"title": "kept"})
    waits = _waits(operator, campaign)
    assert waits["question"]["text"] == "Is /admin in scope?"
    assert waits["budget"]["ref"] == "hypothesis:H-1"
    assert waits["verify"]["ref"] == f"finding:{finding}" and waits["claims"]["count"] == 1

    base = f"/research/campaigns/{campaign}"
    operator.post(f"{base}/directions", json={
        "kind": "answer", "text": "yes", "reply_to": int(waits["question"]["ref"][8:])})
    operator.post(f"{base}/directions", json={"kind": "focus", "text": "admin"})
    operator.post(f"/arenas/{arena}/hypotheses/H-1/tested",
                  json={"contract_id": "H-1", "outcome": "supported"})
    operator.post(f"{base}/knowledge/{entry[10:]}/review", json={"state": "confirmed"})
    r = operator.post(f"/arenas/{arena}/findings/{finding}/verify", json={
        "verdict": "refuted", "note": "it was the owner"})
    assert r.status_code == 200, r.text
    assert not {"question", "budget", "claims", "verify", "no_focus"} & set(
        _waits(operator, campaign))
    assert agent.get(f"{base}/overview").status_code == 403


def test_hypotheses_by_state_owner_and_code_area(sources, lab):  # noqa: F811
    operator, agent, arena, campaign = lab
    sources("app", {"auth/login.py": "a\n", "auth_old/x.py": "a\n", "store/db.py": "a\n"})
    _pin(operator, campaign, "app")
    other = client("agent")
    bind(operator, arena, other, "attacker")
    for key in ("H-auth", "H-store", "H-idle", "H-done"):
        agent.post(f"/arenas/{arena}/hypotheses", json=contract(id=key, dedup_key=key))
    for who, key, path in ((agent, "H-auth", "auth/login.py"), (other, "H-store", "store/db.py"),
                           (agent, "H-done", "auth_old/x.py")):
        assert who.post(f"/arenas/{arena}/code/read",
                        json={"path": path, "hypothesis_id": key}).status_code == 200
    agent.post(f"/arenas/{arena}/hypotheses/H-done/tested",
               json={"contract_id": "H-done", "outcome": "refuted"})

    def keys(**filters):
        page = _get(operator, campaign, "hypotheses", **filters)
        return {row["id"] for row in page["hypotheses"]}
    assert _get(operator, campaign, "hypotheses")["states"] == {
        "open": 1, "testing": 2, "decided": 1}
    assert keys(state="testing") == {"H-auth", "H-store"} and keys(state="open") == {"H-idle"}
    assert keys(owner=other.name) == {"H-store"}
    assert keys(source="app", area="auth/") == {"H-auth"}  # not auth_old
    assert keys(status="open") == {"H-auth", "H-store", "H-idle"}
    page = _get(operator, campaign, "hypotheses", limit=3)
    assert keys(limit=3, before=page["next_before"]) == {"H-auth"}


def test_working_agents_and_the_day_an_arena_ended(lab):  # noqa: F811
    operator, agent, arena, campaign = lab
    old = active_arena()
    operator.post(f"/research/campaigns/{campaign}/arenas", json={"arena_id": old})
    db = Database()
    db.update_deployment(old, status="destroying")
    db.update_deployment(old, status="destroyed")
    later = db_now() + timedelta(days=6)
    with db._session() as session:  # the record is touched again long after
        session.execute(update(Deployment).where(Deployment.id == old).values(updated_at=later))
        session.commit()
    db.record_event(arena, "agent_exec", {"command": "id", "exit_code": 0}, actor=agent.name)
    page = _get(operator, campaign)
    assert [a["arena_id"] for a in page["now"]["working"]] == [arena]
    working = page["now"]["working"][0]["agents"]
    assert [(a["name"], a["last_step"]["target"]) for a in working] == [(agent.name, "id")]
    assert page["ended"][0]["ended_at"][:10] == str(db_now())[:10]
