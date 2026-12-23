"""A crafted Host header must not change which action is recorded or limited.

Starlette before 1.0.1 rebuilt ``request.url`` from the Host header, so its path could
differ from the path that was routed. The action boundary reads the routed path.
"""
import json
import uuid
from datetime import datetime, timedelta

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import Response  # noqa: E402

import actions  # noqa: E402
import api  # noqa: E402
from auth import hash_api_key  # noqa: E402
from models import BudgetAction, Span  # noqa: E402


class ForgedUrlRequest(Request):
    """A request whose rebuilt URL disagrees with the routed path, whatever the
    installed Starlette does with the Host header."""

    @property
    def url(self):
        from starlette.datastructures import URL
        return URL("http://x/forged")


@pytest.fixture
def arena():
    arena_id, key = str(uuid.uuid4()), uuid.uuid4().hex
    api.db.create_deployment(arena_id, arena_id, "custom",
                             expires_at=datetime.now() + timedelta(hours=1))
    api.db.update_deployment(arena_id, status="deploying")
    api.db.update_deployment(arena_id, status="active")
    api.db.create_api_key(hash_api_key(key), f"op-{key[:8]}", "operator")
    return arena_id, key


def _kinds(arena_id):
    with api.db._session() as session:
        return list(session.scalars(select(BudgetAction.kind).where(
            BudgetAction.arena_id == arena_id)))


@pytest.mark.parametrize("host", ["x/arenas/{a}/fake?", "x?a=", "x#"])
def test_forged_host_does_not_change_the_recorded_action(arena, host):
    arena_id, key = arena
    response = TestClient(api.app).post(
        f"/arenas/{arena_id}/exec", json={"node": "n", "command": "id"},
        headers={"X-API-Key": key, "Host": host.format(a=arena_id)})
    if response.status_code == 400:  # a server that refuses the header is fine too
        assert _kinds(arena_id) == []
        return
    assert response.status_code == 200
    assert _kinds(arena_id) == ["exec"]
    with api.db._session() as session:
        attrs = session.scalars(select(Span.attrs).where(Span.arena_id == arena_id)).all()
    routes = [(json.loads(a) if isinstance(a, str) else a)["http.route"] for a in attrs]
    assert routes == ["exec"]


@pytest.mark.anyio
async def test_setup_budget_applies_when_the_url_is_forged(arena):
    arena_id, key = arena
    api.db.record_event(arena_id, "setup_session", {
        "session_id": str(uuid.uuid4()), "command_budget": 1,
        "started_at": datetime.now().isoformat(),
        "expires_at": (datetime.now() + timedelta(minutes=10)).isoformat(),
        "nodes": ["target"],
    }, actor="operator")

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def attempt():
        async def call_next(_request):
            return Response("{}", media_type="application/json")
        request = ForgedUrlRequest({
            "type": "http", "method": "POST", "scheme": "http", "query_string": b"",
            "path": f"/arenas/{arena_id}/setup/step", "server": ("test", 80),
            "headers": [(b"x-api-key", key.encode())]}, receive)
        return await actions.run(
            request, call_next, spec=actions.ActionSpec("setup/step"),
            arena_id=arena_id, db=api.db, authorize=lambda *_: None)

    assert (await attempt()).status_code == 200
    refused = await attempt()
    assert refused.status_code == 429
    assert b"setup command budget exhausted" in refused.body


@pytest.fixture
def anyio_backend():
    return "asyncio"
