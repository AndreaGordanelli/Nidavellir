"""RE-10/RE-11 (ADR-0024): the HTTP tool for a human working beside an agent."""
import json
from datetime import datetime, timedelta

import pytest

import http_actions
import projection
from database import Database
from models import HttpAccount
from tests.research_support import active_arena, bind, client, contract, research_mode

SECRET = "s3cret-session"  # nosec B105 - test value


@pytest.fixture()
def lab(monkeypatch):
    """A target that sets a cookie at /login and records what each request carried."""
    sent = []

    def answer(_record, request, _principal):
        sent.append(request)
        return {"success": True, "status": 200, "body": request.path,
                "body_bytes": len(request.path), "truncated": False,
                "set_cookies": [f"sid={SECRET}; HttpOnly"] if request.path == "/login" else []}
    monkeypatch.setattr(http_actions, "run_arena_http", answer)
    operator, agent = client("operator"), client("agent")
    arena = active_arena()
    bind(operator, arena, agent, "attacker")
    research_mode(operator, arena)
    return operator, agent, arena, sent


def _post(who, arena, path, **fields):
    return who.post(f"/arenas/{arena}/http/request",
                    json={"node": "victim", "path": path, **fields})


def _account(operator, arena, name="alice", **source):
    return operator.post(f"/arenas/{arena}/http/accounts", json={"name": name, **source})


def test_an_operator_takes_over_an_agents_request_as_another_account(lab):
    """The acceptance path on the API: open, change, run, link, send back."""
    operator, agent, arena, sent = lab
    name = agent.post(f"/arenas/{arena}/hypotheses", json=contract()).json()["id"]
    login = _post(operator, arena, "/login").json()["transaction_digest"]
    assert _account(operator, arena, from_digest=login).json()["header_names"] == ["Cookie"]
    _post(agent, arena, "/items/7", hypothesis_id=name,
          headers={"Authorization": "Bearer agent", "Accept": "text/plain"})
    row = operator.get(f"/arenas/{arena}/http/transactions").json()["transactions"][0]
    replay = f"/arenas/{arena}/http/transactions/{row['digest']}/replay"
    assert operator.post(replay, json={"account": "alice", "path": "/items/8"}).status_code == 200
    # Only alice is in the request: the agent's own credential was taken out.
    assert sent[-1].headers == {"Accept": "text/plain", "Cookie": f"sid={SECRET}"}
    assert operator.post(replay, json={"without_account": True}).status_code == 200
    assert sent[-1].headers == {"Accept": "text/plain"}
    rows = operator.get(f"/arenas/{arena}/http/transactions").json()["transactions"]
    assert [r["account"] for r in rows[:3]] == ["no account", "alice", None]
    mine = rows[1]
    assert mine["hypothesis_id"] is None
    linked = operator.post(f"/arenas/{arena}/steps/{mine['id']}/link", json={"hypothesis_id": name})
    assert linked.json()["hypothesis_id"] == name and linked.json()["hypothesis_basis"] == "linked"
    # Sent to the agent: it reads the operation, never the account's credentials.
    url = f"/arenas/{arena}/http/transactions/{mine['digest']}"
    assert agent.get(url).status_code == 403
    operator.post(f"/arenas/{arena}/directions", json={
        "kind": "focus", "text": "8 belongs to bob", "step_id": mine["id"]})
    message = agent.post(f"/arenas/{arena}/directions/deliver").json()["messages"][0]
    assert message["about"]["digest"] == mine["digest"]
    shared = agent.get(url)
    assert shared.json()["transaction"]["request"]["path"] == "/items/8"
    assert SECRET not in shared.text
    assert agent.post(url + "/replay", json={"hypothesis_id": name}).status_code == 403


def test_account_secrets_stay_on_the_server_and_leave_with_the_arena(lab):
    operator, agent, arena, _ = lab
    headers = {"Authorization": f"Bearer {SECRET}"}
    saved = _account(operator, arena, headers=headers)
    assert saved.status_code == 201
    listed = operator.get(f"/arenas/{arena}/http/accounts")
    events = json.dumps(Database().list_events(arena, limit=200), default=str)
    assert SECRET not in saved.text + listed.text + events and "http_account_saved" in events
    assert agent.get(f"/arenas/{arena}/http/accounts").status_code == 403
    assert _account(agent, arena, "mine", headers=headers).status_code == 403
    assert _post(agent, arena, "/", account="alice").status_code == 403
    # Two identities in one request would make an access-control result meaningless.
    assert _post(operator, arena, "/", account="alice",
                 headers={"cookie": "sid=bob"}).status_code == 422
    assert _post(operator, arena, "/", account="nobody").status_code == 404
    db = Database()
    for state in ("destroying", "destroyed"):
        db.update_deployment(arena, status=state)
    with db._session() as session:
        assert session.query(HttpAccount).filter_by(arena_id=arena).count() == 0


def test_requests_group_by_route(lab):
    operator, _, arena, _ = lab
    for path in ("/api/items/1", "/api/items/22", "/api/items/new",
                 "/api/items/3f2504e0-4f89-11d3-9a0c-0305e82c3301"):
        _post(operator, arena, path)
    page = operator.get(f"/arenas/{arena}/http/routes").json()
    assert {(r["route"], r["requests"]) for r in page["routes"]} == {
        ("/api/items/{id}", 3), ("/api/items/new", 1)}
    assert page["routes"][0]["answers"]["2xx"] == 3
    of_route = operator.get(f"/arenas/{arena}/http/transactions",
                            params={"route": "/api/items/{id}"}).json()
    assert of_route["total"] == 3


def test_linking_is_for_operators_and_survives_a_rebuild(lab):
    operator, agent, arena, _ = lab
    name = agent.post(f"/arenas/{arena}/hypotheses", json=contract()).json()["id"]
    _post(operator, arena, "/a")
    step = operator.get(f"/arenas/{arena}/http/transactions").json()["transactions"][0]["id"]
    url = f"/arenas/{arena}/steps/{step}/link"
    assert agent.post(url, json={"hypothesis_id": name}).status_code == 403
    assert operator.post(url, json={"hypothesis_id": "H-none"}).status_code == 404
    assert operator.post(f"/arenas/{active_arena()}/steps/{step}/link",
                         json={"hypothesis_id": name}).status_code == 404
    assert operator.post(url, json={"hypothesis_id": name}).status_code == 200
    with Database()._session() as session:
        before = projection.digest(session)
        projection.rebuild(session)
        assert projection.digest(session) == before


def test_a_route_in_an_included_router_keeps_its_budget(lab):
    """The HTTP routes moved out of api.py; the action boundary must still find them."""
    operator, _, arena, sent = lab
    Database().revise_budget_policy(arena, action_cap=1, actor="operator", reason="re11",
                                    deadline=datetime.now() + timedelta(minutes=5))
    assert [_post(operator, arena, "/").status_code for _ in range(2)] == [200, 429]
    assert len(sent) == 1
