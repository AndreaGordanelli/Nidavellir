"""
Declared string arguments reach the orchestrator verbatim.

FastMCP JSON-decodes a string argument whose annotation is not exactly ``str``.
For ``http_request(body: str | None)`` that turned the body ``'{"a":1}'`` into a
dict and the call failed validation, and ``'null'`` became None, so the body was
dropped. In the long-running campaigns agents fell back to curl through
``run_command``, which leaves no recorded HTTP transaction. These tests drive the
real FastMCP ``call_tool`` path down to the HTTP payload the gateway sends.
"""
import asyncio
import json

import pytest

from gateway.config import GatewayConfig
from gateway.rest_client import RestClient
from gateway.server import _is_optional_str, build_server
from gateway.session import Session
from gateway.stances import Stance
from gateway.tools import GatewayContext

ARENA = "11111111-2222-3333-4444-555555555555"


class _RecordingHTTP:
    def __init__(self):
        self.sent = []

    def request(self, method, url, headers=None, json=None, timeout=None):
        self.sent.append((method, url, json))

        class Resp:
            status_code = 200
            content = b"{}"
            text = "{}"

            @staticmethod
            def json():
                return {}

        return Resp()


def _server():
    http = _RecordingHTTP()
    ctx = GatewayContext(client=RestClient("http://orch:8000", http=http),
                         session=Session(api_key="cg_test", stance=Stance.attacker))
    mcp = build_server(GatewayConfig(env={"NIDAVELLIR_STANCE": "attacker",
                                          "NIDAVELLIR_GATEWAY_HOST": "127.0.0.1"}),
                       context=ctx)
    return mcp, http


def _sent_to(http, suffix):
    matches = [payload for method, url, payload in http.sent
               if method == "POST" and url.endswith(suffix)]
    assert matches, http.sent
    return matches[-1]


@pytest.mark.parametrize("body", [
    '{"a":1}',
    '{"role":"admin","role":"user"}',      # duplicate keys must survive
    '[1, 2,  3]',                         # whitespace must survive
    'null',
    '"quoted"',
    '42',
    'name=x&role=admin',
])
def test_http_request_body_is_sent_verbatim(body):
    mcp, http = _server()
    asyncio.run(mcp.call_tool("http_request", {
        "arena_id": ARENA, "node": "victim", "path": "/api/v1/x", "method": "POST",
        "headers": {"Content-Type": "application/json"}, "body": body}))
    payload = _sent_to(http, f"/arenas/{ARENA}/http/request")
    assert payload["body"] == body
    assert isinstance(payload["body"], str)


def test_report_finding_poc_and_payload_are_sent_verbatim():
    mcp, http = _server()
    poc = '{"steps":[{"curl":"curl -X POST /x"}]}'
    asyncio.run(mcp.call_tool("report_finding", {
        "arena_id": ARENA, "title": "t", "cwe": "CWE-639", "poc": poc,
        "payload": '{"x":1}', "evidence": "[]"}))
    payload = _sent_to(http, f"/arenas/{ARENA}/findings/report")
    assert payload["poc"] == poc
    assert payload["payload"] == '{"x":1}'
    assert payload["evidence"] == "[]"


def test_structured_arguments_still_accept_json_text():
    """The SDK's tolerance for clients that send a dict as JSON text is kept for
    arguments that are not declared strings."""
    mcp, http = _server()
    asyncio.run(mcp.call_tool("http_request", {
        "arena_id": ARENA, "node": "victim", "path": "/",
        "headers": '{"X-Test": "1"}', "params": '{"q": "a"}'}))
    payload = _sent_to(http, f"/arenas/{ARENA}/http/request")
    assert payload["headers"] == {"X-Test": "1"}
    assert payload["params"] == {"q": "a"}


def test_every_optional_string_argument_is_preserved():
    mcp, _ = _server()
    covered = 0
    for tool in mcp._tool_manager.list_tools():
        fields = tool.fn_metadata.arg_model.model_fields
        names = [n for n, f in fields.items() if _is_optional_str(f.annotation)]
        if not names:
            continue
        parsed = tool.fn_metadata.pre_parse_json({n: '{"k":[1]}' for n in names})
        assert parsed == {n: '{"k":[1]}' for n in names}, tool.name
        covered += 1
    assert covered >= 5


def test_optional_str_detection():
    assert _is_optional_str(str | None)
    assert not _is_optional_str(str)
    assert not _is_optional_str(dict[str, str] | None)
    assert not _is_optional_str(int | str | None)
    assert json.loads('"x"') == "x"  # sanity: the SDK skips plain JSON strings itself
