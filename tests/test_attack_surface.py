"""The attack-surface map: declared routes against requested ones, without overclaiming."""
import re
import time

import pytest

import attack_surface
import http_actions
from attack_surface import Declared
from tests.research_support import contract
from tests.test_re04_code_workspace import _pin, lab, sources  # noqa: F401

FLASK = '''from flask import Flask
@app.route("/")
@app.route("/login", methods=["GET", "POST"])
@bp.route("/items/<int:id>")
@bp.route("/items/export")
@bp.route("/admin/users")
'''


@pytest.fixture(autouse=True)
def target(monkeypatch):
    def answer(_record, request, _principal):
        if request.path == "/down":
            return {"success": False, "error": "refused"}
        return {"success": True, "status": 200, "body": "", "body_bytes": 0, "truncated": False}
    monkeypatch.setattr(http_actions, "run_arena_http", answer)


def _send(who, arena, path, **fields):
    who.post(f"/arenas/{arena}/http/request", json={"node": "victim", "path": path, **fields})


def _surface(operator, campaign):
    r = operator.get(f"/research/campaigns/{campaign}/surface")
    assert r.status_code == 200, r.text
    return r.json()


def _states(answer):
    return {f"{'/'.join(row['methods']) or 'ANY'} {row['route']}": row["state"]
            for row in answer["routes"]}


def test_tested_requested_and_untouched_routes(sources, lab):  # noqa: F811
    operator, agent, arena, campaign = lab
    sources("app", {"app/web.py": FLASK, "tests/test_web.py": '@app.route("/only-in-tests")\n',
                    "readme.md": '@app.get("/only-in-docs")\n'})
    assert _surface(operator, campaign)["routes"] == []
    _pin(operator, campaign, "app")
    name = agent.post(f"/arenas/{arena}/hypotheses", json=contract()).json()["id"]
    # The blueprint is mounted under a prefix that its declarations do not show.
    _send(agent, arena, "/shop/items/7", hypothesis_id=name)
    _send(operator, arena, "/shop/items/8")
    _send(operator, arena, "/login", method="POST")
    _send(operator, arena, "/hidden")
    _send(operator, arena, "/down")
    answer = _surface(operator, campaign)
    assert _states(answer) == {
        "GET /": "untouched", "GET/POST /login": "requested", "GET /items/<int:id>": "tested",
        "GET /items/export": "untouched", "GET /admin/users": "untouched",
        "GET /hidden": "undeclared"}
    assert answer["counts"] == {"untouched": 3, "requested": 1, "tested": 1, "unclear": 0,
                                "undeclared": 1}
    row = next(row for row in answer["routes"] if row["state"] == "tested")
    assert (row["path"], row["line"], row["file_opened"]) == ("app/web.py", 4, False)
    assert row["requests"] == 2 and row["arena_id"] == arena
    assert row["requested_as"] == ["GET /shop/items/{id}"]
    source, = answer["sources"]
    assert (source["declared"], source["files"], source["opened"]) == (5, 3, 0)
    agent.post(f"/arenas/{arena}/code/read", json={"path": "app/web.py"})
    answer = _surface(operator, campaign)
    assert answer["sources"][0]["opened"] == 1 and answer["routes"][0]["file_opened"]


def test_only_an_operator_reads_it_and_a_lost_checkout_is_said(sources, lab):  # noqa: F811
    operator, agent, arena, campaign = lab
    repo, _ = sources("app", {"web.py": FLASK})
    _pin(operator, campaign, "app")
    _send(operator, arena, "/login")
    assert agent.get(f"/research/campaigns/{campaign}/surface").status_code == 403
    assert operator.get(f"/research/campaigns/{'0' * 32}/surface").status_code == 404
    repo.rename(repo.parent / ".gone")
    answer = _surface(operator, campaign)
    assert answer["sources"][0]["problem"] and _states(answer) == {"GET /login": "undeclared"}


@pytest.mark.parametrize("file,line,expected", [
    ("a.py", '@router.get("/items/{id}")', ("GET", "/items/{id}")),
    ("a.py", "@api.api_route('/x', methods=['PUT', 'DELETE'])", ("DELETE/PUT", "/x")),
    ("a.py", 'value = cache.get("/x")', None),
    ("shop/urls.py", 'path("items/<int:pk>/", views.item),', ("", "/items/<int:pk>")),
    ("shop/urls.py", 'path("shop/", include("shop.urls")),', None),
    ("shop/files.py", 'path("items/", x),', None),
    ("a.js", "router.post('/items/:id', save)", ("POST", "/items/:id")),
    ("a.js", "app.get('view engine')", None),
    ("a.ts", 'axios.get("/api/items")', None),
    ("a.go", 'r.GET("/items/:id", get)', ("GET", "/items/:id")),
    ("a.go", 'mux.HandleFunc("POST /items/{id}", save)', ("POST", "/items/{id}")),
    ("a.go", 'http.Get("http://example.com/")', None),
    ("A.java", '@GetMapping("/items/{id}")', ("GET", "/items/{id}")),
    ("A.java", '@RequestMapping(value = "/x", method = RequestMethod.POST)', ("POST", "/x")),
    ("A.java", '@RequestMapping("/api")', None),
    ("a.php", "Route::get('/items/{item}', [C::class, 'show']);", ("GET", "/items/{item}")),
    ("A.cs", '[HttpDelete("items/{id}")]', ("DELETE", "/items/{id}")),
    ("config/routes.rb", "  get '/items/:id', to: 'items#show'", ("GET", "/items/:id")),
])
def test_each_framework(sources, file, line, expected):  # noqa: F811
    repo, commit = sources("app", {file: f"first\n{line}\n"})
    rows, complete = attack_surface.declared(repo, commit)
    assert complete and [("/".join(row.methods), row.route) for row in rows] == (
        [expected] if expected else [])


def _claims(declared, *requested):
    rows = tuple(Declared("a.py", n, route, ("GET",)) for n, route in enumerate(declared))
    items = [{"method": "GET", "route": route} for route in requested]
    sure, maybe, known = attack_surface._credit(rows, items)
    return ({declared[n] for n in sure}, {declared[n] for n in maybe}, len(known))


def test_a_request_counts_for_the_route_that_explains_it_best():
    assert _claims(["/items", "/api/items"], "/api/items") == ({"/api/items"}, set(), 1)
    assert _claims(["/<slug>", "/about"], "/about") == ({"/about"}, set(), 1)
    # A route of placeholders only, or the root, does not explain the end of any path.
    assert _claims(["/", "/<id>"], "/a/b") == (set(), set(), 0)
    assert _claims(["/"], "/") == ({"/"}, set(), 1)
    # A path of the target's records is stored as {id}; so is a number in a declaration.
    assert _claims(["/errors/404"], "/errors/{id}") == ({"/errors/404"}, set(), 1)
    for rest in ("/files/{path:path}", "/files/<path:name>", "/files/*", "/files/{name...}"):
        assert _claims([rest], "/v1/files/a/b/c") == ({rest}, set(), 1)
        assert _claims([rest], "/files") == (set(), set(), 0)


def test_two_routers_with_the_same_ending_are_unclear_not_tested():
    rows = (Declared("users.py", 1, "/list", ("GET",)), Declared("items.py", 1, "/list", ("GET",)))
    sure, maybe, _ = attack_surface._credit(rows, [{"method": "GET", "route": "/users/list"}])
    assert not sure and set(maybe) == {0, 1}


def test_a_large_source_stays_quick():
    rows = tuple(Declared("a.py", n, f"/v1/part{n}/<id>/edit", ("GET",)) for n in range(2000))
    items = [{"method": "GET", "route": f"/v1/part{n}/{{id}}/edit"} for n in range(300)]
    start = time.perf_counter()
    sure, _, _ = attack_surface._credit(rows, items)
    assert len(sure) == 300 and time.perf_counter() - start < 10
    for _, _, pattern, _ in attack_surface.ROUTES:
        for text in ("@a." * 130, '@RequestMapping(' + "value" * 75, "path(" * 80, "aRouter" * 57):
            start = time.perf_counter()
            pattern.search(text)
            assert time.perf_counter() - start < 1, (re.escape(text[:20]), pattern.pattern)
