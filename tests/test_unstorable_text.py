"""Text that PostgreSQL or a JSON response cannot carry: a NUL and a lone surrogate."""
import json

import pytest
from tests.research_support import active_arena, bind, client

NUL = "GIF\x00\x01"
SHOWN = "GIF\ufffd\x01"
LONE = "\ud800"


def _send(c, path, body):
    """Escaped JSON, as a client sends it. httpx itself refuses a lone surrogate."""
    return c.post(path, content=json.dumps(body), headers={"Content-Type": "application/json"})


@pytest.fixture()
def arena():
    operator, agent, arena_id = client("operator"), client("agent"), active_arena()
    bind(operator, arena_id, agent)
    return operator, agent, arena_id


def test_a_finding_with_binary_output_is_saved(arena):
    from database import Database
    from models import Finding

    operator, agent, arena_id = arena
    r = _send(agent, f"/arenas/{arena_id}/findings", {"title": NUL, "evidence": NUL})
    assert r.status_code == 200, r.text
    event, = operator.get("/events", params={"type": "finding", "limit": 1}).json()["events"]
    assert event["lab_id"] == arena_id and event["payload"]["evidence"] == NUL
    db = Database()
    with db._session() as session:
        row = session.query(Finding).filter_by(arena_id=arena_id).one()
    assert row.title == (SHOWN if db._engine.dialect.name == "postgresql" else NUL)


def test_a_nul_in_a_lookup_finds_nothing(arena):
    operator, _, _ = arena
    assert operator.get("/search", params={"q": NUL}).status_code == 200
    assert operator.get("/events", params={"type": NUL}).json() == {"events": []}
    assert operator.get("/status/a%00b").status_code == 404


def test_invalid_unicode_is_refused_not_an_error(arena):
    _, agent, arena_id = arena
    r = _send(agent, f"/arenas/{arena_id}/findings", {"title": LONE})
    assert r.status_code == 422
    error, = r.json()["detail"]
    assert error["loc"] == ["body", "title"] and error["type"] == "string_unicode"


@pytest.mark.parametrize("as_text", [False, True])
def test_a_scenario_that_is_not_valid_unicode_is_not_saved(arena, as_text):
    operator, _, _ = arena
    spec = {"schema": "nidavellir/v3", "name": LONE,
            "nodes": [{"name": "web", "image": "alpine", "role": "victim"}]}
    r = _send(operator, "/scenarios",
              {"id": "not-unicode", "spec": json.dumps(spec) if as_text else spec})
    assert r.status_code == 422, r.text
    assert "not-unicode" not in operator.get("/scenarios").text
