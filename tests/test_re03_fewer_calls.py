"""RE-03: bounded waits, drafts that keep a report's text, and the budget left."""
import asyncio
import threading
import time
import typing

import pytest

import api
import poc_routes
import http_actions
import research_integrity as ri
from database import Database
from tests.research_support import active_arena, bind, client, contract, research_mode
from tests.test_poc_execution import _active_docker_arena

ROOT = {"invariant": "only the owner deletes", "owner_lifetime": "request", "source": "DELETE /x",
        "sink": "Store.delete", "missing_check": "owner", "oracle": "gone"}


@pytest.fixture()
def lab():
    operator, agent = client("operator"), client("agent")
    arena = active_arena()
    bind(operator, arena, agent, "attacker")
    return operator, agent, arena


# --- drafts -----------------------------------------------------------------------


def test_every_gap_is_listed_at_once_and_the_text_survives(lab):
    operator, agent, arena = lab
    research_mode(operator, arena)
    long = "observed " * 600
    report = {"title": "Owner check missing", "severity": "urgent", "evidence": long,
              "transaction_digests": ["sha256:" + "0" * 64], "hypothesis_id": "H-none",
              "writeup": {"impact": 7}, "impact_notes": "wrong name, real text"}
    refused = agent.post(f"/arenas/{arena}/findings/report", json=report)
    assert refused.status_code == 422
    answer = refused.json()["detail"]
    assert {gap["field"] for gap in answer["gaps"]} == {
        "severity", "evidence", "transaction_digests", "hypothesis_id", "writeup", "root_cause",
        "impact_notes"}
    problems = {gap["field"]: gap["problem"] for gap in answer["gaps"]}
    assert "'critical'" in problems["severity"] and str(len(long)) in problems["evidence"]
    assert operator.get(f"/arenas/{arena}/finding-drafts").json()["drafts"][0]["fields"] == report
    assert Database().list_events(arena, types=("finding",)) == []
    # A lost answer and a retry keep one draft.
    again = agent.post(f"/arenas/{arena}/findings/report", json=report).json()["detail"]
    assert again["draft_id"] == answer["draft_id"]

    fixed = agent.post(f"/arenas/{arena}/findings/report", json={
        "draft_id": answer["draft_id"], "severity": "high", "evidence": long[:4000],
        "transaction_digests": None, "hypothesis_id": None, "writeup": None,
        "impact_notes": "", "root_cause": ROOT})
    assert fixed.status_code == 200, fixed.text
    # Confirmation is as strict as before: what it still needs is named, not waived.
    assert fixed.json()["missing_for_confirmation"] == list(ri.CAUSALITY_PARTS)
    event = Database().list_events(arena, types=("finding",))[0]["payload"]
    assert event["title"] == "Owner check missing" and event["severity"] == "high"
    assert operator.get(f"/arenas/{arena}/finding-drafts").json()["drafts"] == []
    replay = agent.post(f"/arenas/{arena}/findings/report", json={"draft_id": answer["draft_id"]})
    assert replay.json()["finding_id"] == fixed.json()["finding_id"]


def test_a_draft_belongs_to_its_agent(lab):
    operator, agent, arena = lab
    other = client("agent")
    draft = agent.post(f"/arenas/{arena}/findings/report", json={"evidence": "mine"}).json()[
        "detail"]["draft_id"]
    assert other.post(f"/arenas/{arena}/findings/report", json={"title": "t"}).status_code == 403
    bind(operator, arena, other, "attacker")
    taken = other.post(f"/arenas/{arena}/findings/report", json={"title": "t", "draft_id": draft})
    assert taken.json()["detail"]["code"] == "draft_refused"
    assert other.get(f"/arenas/{arena}/finding-drafts").json()["drafts"] == []
    seen = {e["type"] for e in other.get(f"/deployments/{arena}/events").json()["events"]}
    assert "finding_draft" not in seen


def _server(answers):
    from gateway.config import GatewayConfig
    from gateway.server import build_server
    from gateway.session import Session
    from gateway.stances import Stance
    from gateway.tools import GatewayContext

    class Fake:
        def __getattr__(self, name):
            return lambda *args, **kw: answers.append((name, args, kw)) or {"recorded": True}
    return build_server(GatewayConfig({"NIDAVELLIR_STANCE": "attacker"}), context=GatewayContext(client=Fake(), session=Session(
        "k", Stance.attacker)))


def test_the_gateway_forwards_a_report_whatever_its_shape():
    sent = []
    server = _server(sent)
    asyncio.run(server.call_tool("report_finding", {
        "arena_id": "a", "title": 5, "evidence": '{"id": 7}', "root_cause": "in prose",
        "transaction_digests": "sha256:x", "impact": "misnamed"}))
    report = next(args[2] for name, args, _ in sent if name == "report_finding")
    assert report == {
        "title": 5, "evidence": '{"id": 7}', "root_cause": "in prose",
        "transaction_digests": "sha256:x", "impact": "misnamed"}


def test_tool_descriptions_state_the_values_the_orchestrator_accepts():
    """They live in two services; this is what keeps them the same."""
    tools = {tool.name: f"{tool.description} {tool.inputSchema}"
             for tool in asyncio.run(_server([]).list_tools())}
    severities = typing.get_args(typing.get_args(
        api.FindingRequest.model_fields["severity"].annotation)[0])
    assert all(value in tools["report_finding"] for value in severities)
    for name, field in api.FindingRequest.model_fields.items():
        assert name in tools["report_finding"]
        limit = next((m.max_length for m in field.metadata if hasattr(m, "max_length")), None)
        if limit and name not in ("hypothesis_id", "variant_of"):
            assert str(limit) in tools["report_finding"], name
    assert all(value in tools["register_hypothesis"] for value in ri.SOURCES)
    assert f"1-{ri.MAX_PROBE_BUDGET}" in tools["register_hypothesis"]
    assert all(value in tools["mark_hypothesis_tested"] for value in ri.OUTCOMES)
    assert f"0-{poc_routes.MAX_WAIT_SECONDS}" in tools["submit_poc"]
    assert f"0-{poc_routes.MAX_WAIT_SECONDS}" in tools["poc_result"]
    assert f"1-{poc_routes.config.POC_MAX_TIMEOUT_SECONDS}" in tools["submit_poc"]


# --- waits and budget ---------------------------------------------------------------


def test_a_wait_returns_the_result_as_soon_as_the_job_finishes(monkeypatch):
    db = Database()
    arena = _active_docker_arena(db, "poc-wait-arena")
    operator, agent = client("operator"), client("agent")
    bind(operator, arena, agent, "attacker")

    def worker(job_id, after=0.6):
        def finish():
            time.sleep(after)
            db.claim_poc_job(job_id, "worker")
            db.finish_poc_job(job_id, state="succeeded", result={"success": True, "stdout": "ok"},
                              runner_image_id=None, cleanup_state="complete", cleanup_error=None)
        threading.Thread(target=finish).start()
    monkeypatch.setattr(poc_routes.run_poc_job, "delay", worker)
    body = {"source": "print(1)", "idempotency_key": "wait-key-1", "wait_seconds": 20}
    started = time.monotonic()
    answer = agent.post(f"/arenas/{arena}/poc-jobs", json=body).json()
    assert answer["job"]["result"]["stdout"] == "ok" and time.monotonic() - started < 10

    # Not finished in time: the job id, and what to do next. One read then ends it.
    monkeypatch.setattr(poc_routes.run_poc_job, "delay", lambda job_id: worker(job_id, 2))
    body.update(idempotency_key="wait-key-2", wait_seconds=1)
    pending = agent.post(f"/arenas/{arena}/poc-jobs", json=body).json()
    assert "result" not in pending["job"] and "wait_seconds" in pending["next"]
    job = f"/arenas/{arena}/poc-jobs/{pending['job']['id']}"
    assert agent.get(f"{job}?wait_seconds=46").status_code == 422
    # When every waiting place is taken, the answer comes at once instead of queueing.
    monkeypatch.setattr(poc_routes, "_waiters", threading.BoundedSemaphore(1))
    with poc_routes._waiters:
        started = time.monotonic()
        assert agent.get(f"{job}?wait_seconds=20").json()["job"]["state"] != "succeeded"
        assert time.monotonic() - started < 1
    assert agent.get(f"{job}?wait_seconds=20").json()["job"]["result"]["stdout"] == "ok"


def test_probe_answers_carry_the_budget_left(lab, monkeypatch):
    operator, agent, arena = lab
    research_mode(operator, arena)
    monkeypatch.setattr(http_actions, "run_arena_http", lambda _r, request, _p: (
        {"success": False, "error": "refused"} if request.path == "/down" else
        {"success": True, "status": 200, "body": "", "body_bytes": 0, "truncated": False}))
    name = agent.post(f"/arenas/{arena}/hypotheses", json=contract(probe_budget=4)).json()["id"]
    url = f"/arenas/{arena}/http"
    first = agent.post(f"{url}/request", json={"node": "victim", "path": "/", "hypothesis_id": name})
    assert first.json()["hypothesis"] == {"id": name, "probe_budget": 4, "probes_left": 3}
    replay = agent.post(f"{url}/transactions/{first.json()['transaction_digest']}/replay",
                        json={"hypothesis_id": name})
    assert replay.json()["hypothesis"]["probes_left"] == 2
    down = agent.post(f"{url}/request", json={"node": "victim", "path": "/down",
                                              "hypothesis_id": name})
    assert "1 of 4 probes left" in down.json()["detail"]
    run = agent.post(f"/arenas/{arena}/exec", json={"node": "victim", "command": "id",
                                                    "hypothesis_id": name})
    assert run.json()["hypothesis"]["probes_left"] == 0
