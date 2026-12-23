"""The HAR export: a file other tools can open, without the credentials of the target."""
import base64
import json
import time

import pytest

import http_actions
import http_har
import http_transactions
from tests.research_support import active_arena, bind, client

SID = "9f8e7d6c5b4a-session"
TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJib2IifQ.c2lnbmF0dXJlLXZhbHVl"  # nosec B105 - test value
PASSWORD = "correct-horse-battery"  # nosec B105 - test value


@pytest.fixture()
def lab(monkeypatch):
    """A target that logs in with a cookie and repeats what it was sent."""
    def answer(_record, request, _principal):
        login = request.path == "/login"
        body = "welcome" if login else f"you sent {json.dumps(request.headers)} {request.body}"
        return {"success": True, "status": 200, "reason": "OK", "http_version": "HTTP/1.1",
                "headers": {"content-type": "text/plain", "x-internal": "yes",
                            **({"set-cookie": f"sid={SID}; HttpOnly"} if login else {})},
                "set_cookies": [f"sid={SID}; HttpOnly"] if login else [],
                "body": body, "body_bytes": len(body), "truncated": False, "elapsed_ms": 1500}
    monkeypatch.setattr(http_actions, "run_arena_http", answer)
    operator, agent, arena = client("operator"), client("agent"), active_arena()
    bind(operator, arena, agent, "attacker")
    return operator, agent, arena


def _send(who, arena, path, **fields):
    r = who.post(f"/arenas/{arena}/http/request", json={"node": "victim", "path": path, **fields})
    assert r.status_code == 200, r.text
    return r.json()["transaction_digest"]


def _har(operator, arena, **params):
    r = operator.get(f"/arenas/{arena}/http/har", params=params)
    assert r.status_code == 200, r.text
    return r.json()["log"], r.text


def test_the_ledger_becomes_a_har_file_oldest_first(lab):
    operator, agent, arena = lab
    _send(operator, arena, "/login")
    digest = _send(agent, arena, "/items", method="POST", params={"q": "a b"}, body="name=axe",
                   headers={"Content-Type": "text/plain", "X-Forwarded-For": "10.1.2.3"})
    log, _ = _har(operator, arena)
    assert log["version"] == "1.2" and log["comment"].startswith("2 of 2 ")
    assert [entry["request"]["url"] for entry in log["entries"]] == [
        "http://victim/login", "http://victim/items?q=a+b"]
    entry = log["entries"][1]
    # What HAR 1.2 requires of an entry; a reader refuses the file without them.
    assert {"startedDateTime", "time", "request", "response", "cache", "timings"} <= entry.keys()
    assert {"method", "url", "httpVersion", "cookies", "headers", "queryString", "headersSize",
            "bodySize"} <= entry["request"].keys()
    assert {"status", "statusText", "httpVersion", "cookies", "headers", "content", "redirectURL",
            "headersSize", "bodySize"} <= entry["response"].keys()
    assert entry["request"]["postData"] == {"mimeType": "text/plain", "text": "name=axe"}
    # A header this module does not know is named, not shown.
    assert {"name": "X-Forwarded-For", "value": "[withheld]"} in entry["request"]["headers"]
    assert "x-internal" not in json.dumps(entry["response"]["headers"])
    assert entry["time"] == entry["timings"]["wait"] == 1500
    assert entry["_digest"] == digest and entry["_actor"] == agent.name


def test_credentials_are_withheld_wherever_they_appear(lab):
    operator, _, arena = lab
    _send(operator, arena, "/login", params={"api_key": "short"},
          body=json.dumps({"password": "p@ss"}))
    # Before the request that carries it as a credential: every entry is checked.
    _send(operator, arena, f"/reset/{SID}", params={"next": TOKEN})
    basic = base64.b64encode(f"bob:{PASSWORD}".encode()).decode()
    for headers in ({"Cookie": f"sid={SID}"}, {"Authorization": f"Bearer {TOKEN}"},
                    {"Authorization": f"Basic {basic}"}, {"X-Session-Id": TOKEN[::-1]}):
        _send(operator, arena, "/me", headers=headers, body=f"again {PASSWORD}")
    log, text = _har(operator, arena)
    assert len(log["entries"]) == 6
    for secret in (SID, *TOKEN.split("."), TOKEN[::-1], basic, PASSWORD, "p@ss", "short"):
        assert secret not in text


def test_filters_and_the_store_decide_what_is_exported(lab):
    operator, agent, arena = lab
    _send(operator, arena, "/login")
    gone = _send(agent, arena, "/items")
    log, _ = _har(operator, arena, actor=agent.name)
    assert [entry["_digest"] for entry in log["entries"]] == [gone]
    http_transactions._paths(arena, gone)[0].unlink()
    log, _ = _har(operator, arena)
    assert len(log["entries"]) == 1 and log["comment"].startswith("1 of 2 ")
    assert agent.get(f"/arenas/{arena}/http/har").status_code == 403
    assert operator.get("/arenas/none/http/har").status_code == 404


def test_a_cut_body_leaves_no_part_of_a_credential():
    text, clipped = http_har._body("x " * (http_har.BODY_CHARS // 2 - 4) + SID, {SID})
    assert clipped and SID[:4] not in text and len(text) <= http_har.BODY_CHARS


def test_masking_grows_with_the_text_and_not_with_the_credentials():
    secrets = {f"credential-{n}" for n in range(5_000)}
    start = time.perf_counter()
    for text in ("word " * 400_000, "a" * 2_000_000):
        http_har._mask(text, secrets)
    assert time.perf_counter() - start < 5


def test_the_console_downloads_the_file(monkeypatch):
    pytest.importorskip("flask_wtf")
    from tests.test_webui import _login, webui_app
    import app as webui

    class Answer:
        status_code, content = 200, b'{"log": {}}'
    seen = {}
    monkeypatch.setattr(webui.requests, "get", lambda url, **kw: seen.update(url=url, **kw) or Answer)
    webui_app.config["TESTING"] = True
    console = webui_app.test_client()
    assert console.get("/api/console/arenas/a1/http/har").status_code == 302 and not seen
    _login(console)
    r = console.get("/api/console/arenas/a1/http/har?actor=bot")
    assert r.status_code == 200 and r.data == Answer.content
    assert r.headers["Content-Disposition"] == 'attachment; filename="http-a1.har"'
    assert seen["url"].endswith("/arenas/a1/http/har") and seen["params"] == {"actor": "bot"}
    Answer.status_code = 403
    assert console.get("/api/console/arenas/a1/http/har").status_code == 403
