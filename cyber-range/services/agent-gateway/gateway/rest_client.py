"""
Thin HTTP client over the orchestrator REST API.

The gateway proxies the lifecycle endpoints (it never imports the orchestrator),
forwarding the agent's API key so the orchestrator remains the authn/authz and
audit authority. The HTTP layer is injectable (`http=`) so tool logic is
unit-tested with a fake transport — no live server required.
"""
import logging
import urllib.parse
import uuid

logger = logging.getLogger(__name__)

# Cap echoed upstream error bodies so a noisy 5xx can't flood logs/traces.
_MAX_ERROR_BODY = 500


class GatewayRestError(Exception):
    """An upstream REST call failed (non-2xx) or could not be reached."""


def _with_hypothesis(body: dict, hypothesis_id: str | None) -> dict:
    """R1: cite a hypothesis only when one is given (research-mode arenas)."""
    if hypothesis_id:
        body["hypothesis_id"] = hypothesis_id
    return body


# Waiting longer than the orchestrator may legitimately take. The default REST
# timeout (15 s) suits reads; several tools wrap work with its own, longer bound:
# a command's own timeout (exec up to 120 s, setup up to 600 s), or a disposable
# runner container (HTTP/replay: curl's 15 s plus container start; browser: proxy
# readiness up to 20 s plus the 12 s visit; report_finding may run a validator).
# Timing out first reports "unreachable" for work that then completes and is
# recorded, and a retry records it twice.
OPERATION_OVERHEAD_SECONDS = 30.0
SLOW_OPERATION_SECONDS = 90.0


def _is_read_timeout(exc: Exception) -> bool:
    """A timeout after the request was sent (not a refused or failed connect)."""
    names = {cls.__name__ for cls in type(exc).__mro__}
    if "ConnectTimeout" in names:
        return False
    return bool(names & {"ReadTimeout", "Timeout", "TimeoutError"})


class RestClient:
    # Class defaults keep subclasses that skip __init__ (test doubles) working.
    timeout: float = 15.0
    slow_timeout: float = SLOW_OPERATION_SECONDS

    def __init__(self, base_url: str, timeout: float = 15.0, http=None,
                 slow_timeout: float = SLOW_OPERATION_SECONDS):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        # For runner-backed or validating operations; never below `timeout`.
        self.slow_timeout = max(float(slow_timeout), float(timeout))
        self._http = http  # injectable; lazily import `requests` otherwise

    def _bounded(self, seconds) -> float:
        """Wait for an operation with its own bound: that bound plus overhead."""
        try:
            own = float(seconds)
        except (TypeError, ValueError):
            own = 0.0
        return max(self.timeout, own + OPERATION_OVERHEAD_SECONDS)

    @property
    def http(self):
        if self._http is None:
            import requests

            self._http = requests
        return self._http

    @staticmethod
    def _headers(api_key: str) -> dict:
        from gateway.spans import traceparent  # OBS-03: nest orchestrator spans

        headers = {"X-API-Key": api_key}
        parent = traceparent()
        if parent:
            headers["traceparent"] = parent
            # OBS-07: orchestrator logs for this tool call share one request ID.
            headers["X-Request-ID"] = f"gw-{parent.split('-')[2]}"
        return headers

    def report_span(self, api_key: str, arena_id: str, span: dict) -> dict:
        """OBS-03: report one tool-call span (best-effort for the caller)."""
        return self._request("POST", f"/arenas/{arena_id}/spans", api_key, json=span)

    def _request(self, method: str, path: str, api_key: str, json: dict | None = None,
                 timeout: float | None = None, answer_code: str | None = None):
        """``answer_code``: a 422 with this code is an answer to act on, not a failure."""
        url = f"{self.base_url}{path}"
        wait = max(self.timeout, timeout) if timeout else self.timeout
        try:
            resp = self.http.request(
                method,
                url,
                headers=self._headers(api_key),
                json=json,
                timeout=wait,
            )
        except Exception as e:  # network/transport failure
            if _is_read_timeout(e):
                # The request was sent; the orchestrator may still finish and
                # record it. Say so, so a caller checks before retrying.
                raise GatewayRestError(
                    f"{method} {path}: no answer within {wait:.0f}s; the outcome is "
                    "unknown and the operation may still complete upstream. Check "
                    "list_http_transactions / digest / list_hypotheses before "
                    "retrying: a blind retry can record it twice") from e
            raise GatewayRestError(f"{method} {path}: upstream unreachable ({e})") from e

        if resp.status_code == 422 and answer_code:
            detail = (resp.json() or {}).get("detail")
            if isinstance(detail, dict) and detail.get("code") == answer_code:
                return detail
        if resp.status_code >= 400:
            body = (resp.text or "")[:_MAX_ERROR_BODY]
            raise GatewayRestError(f"{method} {path} -> {resp.status_code}: {body}")
        if resp.status_code == 204 or not resp.content:
            return {}
        return resp.json()

    # --- lifecycle endpoints --------------------------------------------------

    def list_scenarios(self, api_key: str) -> dict:
        return self._request("GET", "/scenarios", api_key)

    def deploy(self, api_key: str, scenario: str, instance_id: str, provider: str | None = None) -> dict:
        body = {"scenario": scenario, "instance_id": instance_id}
        if provider:
            body["provider"] = provider
        return self._request("POST", "/deploy", api_key, json=body)

    def status(self, api_key: str, instance_id: str) -> dict:
        return self._request("GET", f"/status/{instance_id}", api_key)

    def budget_status(self, api_key: str, arena_id: str) -> dict:
        return self._request("GET", f"/arenas/{arena_id}/budget", api_key)

    def extend_arena(self, api_key: str, arena_id: str, seconds: int,
                     idempotency_key: str | None = None) -> dict:
        body: dict = {"seconds": seconds}
        if idempotency_key:
            body["idempotency_key"] = idempotency_key
        return self._request("POST", f"/arenas/{arena_id}/extend", api_key, json=body)

    def digest(self, api_key: str, arena_id: str) -> dict:
        return self._request("GET", f"/arenas/{arena_id}/digest", api_key)

    def runtime_capabilities(self, api_key: str, arena_id: str) -> dict:
        return self._request("GET", f"/arenas/{arena_id}/capabilities", api_key)

    def open_forward(self, api_key: str, arena_id: str, foothold: str,
                     target: str, service_id: str, lifetime_seconds: int,
                     idempotency_key: str) -> dict:
        return self._request("POST", f"/arenas/{arena_id}/forwards", api_key,
                             json={"foothold": foothold, "target": target,
                                   "service_id": service_id,
                                   "lifetime_seconds": lifetime_seconds,
                                   "idempotency_key": idempotency_key})

    def forward_status(self, api_key: str, arena_id: str, forward_id: str) -> dict:
        return self._request("GET", f"/arenas/{arena_id}/forwards/{forward_id}", api_key)

    def revoke_forward(self, api_key: str, arena_id: str, forward_id: str) -> dict:
        return self._request("POST", f"/arenas/{arena_id}/forwards/{forward_id}/revoke",
                             api_key)

    def stop_arena(self, api_key: str, arena_id: str, reason: str) -> dict:
        return self._request("POST", f"/arenas/{arena_id}/stop", api_key,
                             json={"reason": reason, "idempotency_key": uuid.uuid4().hex})

    def resume_arena(self, api_key: str, arena_id: str, reason: str) -> dict:
        return self._request("POST", f"/arenas/{arena_id}/resume", api_key,
                             json={"reason": reason, "idempotency_key": uuid.uuid4().hex})

    def emergency_stop(self, api_key: str, reason: str) -> dict:
        return self._request("POST", "/system/emergency-stop", api_key,
                             json={"reason": reason, "idempotency_key": uuid.uuid4().hex})

    def clear_emergency_stop(self, api_key: str, reason: str) -> dict:
        return self._request("POST", "/system/emergency-stop/clear", api_key,
                             json={"reason": reason, "idempotency_key": uuid.uuid4().hex})

    def destroy(self, api_key: str, instance_id: str) -> dict:
        return self._request("DELETE", f"/destroy/{instance_id}", api_key)

    def list_deployments(self, api_key: str) -> dict:
        return self._request("GET", "/deployments", api_key)

    def exec_command(self, api_key: str, arena_id: str, node: str, command: str,
                     timeout: int = 30, hypothesis_id: str | None = None) -> dict:
        return self._request(
            "POST", f"/arenas/{arena_id}/exec", api_key,
            json=_with_hypothesis({"node": node, "command": command, "timeout": timeout},
                                  hypothesis_id),
            timeout=self._bounded(timeout),
        )

    def transfer_upload(
        self, api_key: str, arena_id: str, path: str, content_b64: str,
        node: str | None = None,
    ) -> dict:
        body = {"path": path, "content_b64": content_b64}
        if node:
            body["node"] = node
        return self._request(
            "POST", f"/arenas/{arena_id}/files/upload", api_key, json=body,
            timeout=self.slow_timeout,
        )

    def transfer_download(
        self, api_key: str, arena_id: str, path: str, node: str | None = None,
        offset: int = 0, max_bytes: int = 262144,
    ) -> dict:
        body = {"path": path, "offset": int(offset), "max_bytes": int(max_bytes)}
        if node:
            body["node"] = node
        return self._request(
            "POST", f"/arenas/{arena_id}/files/download", api_key, json=body,
            timeout=self.slow_timeout,
        )

    def browser_visit(
        self, api_key: str, arena_id: str, node: str, path: str = "/",
        params: dict[str, str] | None = None, wait_ms: int = 1500,
        hypothesis_id: str | None = None,
    ) -> dict:
        return self._request(
            "POST", f"/arenas/{arena_id}/browser/visit", api_key,
            json=_with_hypothesis({
                "node": node, "path": path, "params": params or {},
                "wait_ms": int(wait_ms),
            }, hypothesis_id),
            timeout=self.slow_timeout,
        )

    def http_request(
        self, api_key: str, arena_id: str, node: str, path: str = "/",
        params: dict[str, str] | None = None, method: str = "GET",
        headers: dict[str, str] | None = None, body: str | None = None,
        hypothesis_id: str | None = None,
    ) -> dict:
        payload: dict = _with_hypothesis({"node": node, "path": path, "method": method},
                                         hypothesis_id)
        if params:
            payload["params"] = params
        if headers:
            payload["headers"] = headers
        if body is not None:
            payload["body"] = body
        return self._request(
            "POST", f"/arenas/{arena_id}/http/request", api_key, json=payload,
            timeout=self.slow_timeout,
        )

    def http_transactions(
        self, api_key: str, arena_id: str, limit: int | None = None,
        offset: int = 0, **filters,
    ) -> dict:
        query = urllib.parse.urlencode(
            {k: v for k, v in {"limit": limit, "offset": offset, **filters}.items() if v}
        )
        suffix = f"?{query}" if query else ""
        return self._request(
            "GET", f"/arenas/{arena_id}/http/transactions{suffix}", api_key
        )

    def http_transaction(self, api_key: str, arena_id: str, digest: str) -> dict:
        encoded = urllib.parse.quote(digest, safe="")
        return self._request(
            "GET", f"/arenas/{arena_id}/http/transactions/{encoded}", api_key
        )

    def http_comparison(self, api_key: str, arena_id: str, left: str, right: str) -> dict:
        query = urllib.parse.urlencode({"left": left, "right": right})
        return self._request("GET", f"/arenas/{arena_id}/http/comparison?{query}", api_key)

    def http_replay(
        self, api_key: str, arena_id: str, digest: str, *,
        node: str | None = None, path: str | None = None,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        method: str | None = None, body: str | None = None,
        replace_params: bool = False,
        credential_source_digest: str | None = None,
        credential_header_names: list[str] | None = None,
        hypothesis_id: str | None = None,
    ) -> dict:
        encoded = urllib.parse.quote(digest, safe="")
        payload: dict = _with_hypothesis({}, hypothesis_id)
        for key, val in (
            ("node", node), ("path", path), ("params", params),
            ("headers", headers), ("method", method), ("body", body),
            ("replace_params", replace_params),
            ("credential_source_digest", credential_source_digest),
            ("credential_header_names", credential_header_names),
        ):
            if val is not None:
                payload[key] = val
        return self._request(
            "POST",
            f"/arenas/{arena_id}/http/transactions/{encoded}/replay",
            api_key, json=payload, timeout=self.slow_timeout,
        )

    def submit_poc(
        self, api_key: str, arena_id: str, source: str, *,
        target_node: str | None = None, transfer_files: list[str] | None = None,
        timeout_seconds: int = 30, memory_mb: int = 128,
        cpu_millis: int = 500, pids: int = 32,
        idempotency_key: str, hypothesis_id: str | None = None, wait_seconds: int = 0,
    ) -> dict:
        return self._request(
            "POST", f"/arenas/{arena_id}/poc-jobs", api_key,
            json=_with_hypothesis({
                "source": source, "target_node": target_node,
                "transfer_files": transfer_files or [],
                "timeout_seconds": timeout_seconds, "memory_mb": memory_mb,
                "cpu_millis": cpu_millis, "pids": pids,
                "idempotency_key": idempotency_key, "wait_seconds": wait_seconds,
            }, hypothesis_id),
            timeout=self.slow_timeout,
        )

    # --- R1 research integrity: hypothesis contracts ---------------------------

    def register_hypothesis(self, api_key: str, arena_id: str, contract: dict,
                            reopens: str | None = None) -> dict:
        query = f"?{urllib.parse.urlencode({'reopens': reopens})}" if reopens else ""
        return self._request("POST", f"/arenas/{arena_id}/hypotheses{query}", api_key,
                             json=contract)

    def list_hypotheses(self, api_key: str, arena_id: str, status: str | None = None,
                        before: int | None = None) -> dict:
        query = urllib.parse.urlencode({key: value for key, value in
                                        (("status", status), ("before", before))
                                        if value is not None})
        return self._request("GET", f"/arenas/{arena_id}/hypotheses{'?' if query else ''}{query}",
                             api_key)

    def mark_hypothesis_tested(self, api_key: str, arena_id: str, hypothesis_id: str,
                               outcome: str, note: str | None = None,
                               finding_ids: list[str] | None = None) -> dict:
        encoded = urllib.parse.quote(hypothesis_id, safe="")
        body: dict = {"contract_id": hypothesis_id, "outcome": outcome,
                      "finding_ids": finding_ids or []}
        if note:
            body["note"] = note
        return self._request("POST", f"/arenas/{arena_id}/hypotheses/{encoded}/tested",
                             api_key, json=body)

    def poc_job(self, api_key: str, arena_id: str, job_id: str, wait_seconds: int = 0) -> dict:
        query = f"?wait_seconds={int(wait_seconds)}" if wait_seconds else ""
        return self._request("GET", f"/arenas/{arena_id}/poc-jobs/{job_id}{query}", api_key,
                             timeout=self.timeout + wait_seconds)

    def cancel_poc(self, api_key: str, arena_id: str, job_id: str) -> dict:
        return self._request(
            "POST", f"/arenas/{arena_id}/poc-jobs/{job_id}/cancel", api_key, json={}
        )

    def list_events(self, api_key: str, arena_id: str, limit: int = 100) -> dict:
        return self._request(
            "GET", f"/deployments/{arena_id}/events?limit={int(limit)}", api_key
        )

    def mitm_observe(self, api_key: str, arena_id: str, seconds: int = 6,
                     max_packets: int = 200) -> dict:
        return self._request(
            "POST", f"/arenas/{arena_id}/mitm/observe", api_key,
            json={"seconds": seconds, "max_packets": max_packets},
            timeout=self._bounded(seconds),
        )

    def report_finding(self, api_key: str, arena_id: str, report: dict) -> dict:
        """The report as the agent wrote it: the orchestrator keeps it, then checks it."""
        return self._request("POST", f"/arenas/{arena_id}/findings/report", api_key, json=report,
                             timeout=self.slow_timeout, answer_code="finding_incomplete")

    def deliver_messages(self, api_key: str, arena_id: str, everything: bool = False) -> dict:
        return self._request("POST", f"/arenas/{arena_id}/directions/deliver"
                             f"{'?everything=true' if everything else ''}", api_key)

    def ask_operator(self, api_key: str, arena_id: str, question: str,
                     hypothesis_id: str | None = None) -> dict:
        return self._request("POST", f"/arenas/{arena_id}/directions/ask", api_key,
                             json=_with_hypothesis({"text": question}, hypothesis_id))

    def answer_operator(self, api_key: str, arena_id: str, message_id: int, state: str,
                        reply: str | None = None) -> dict:
        return self._request("POST", f"/arenas/{arena_id}/directions/{int(message_id)}/receipt",
                             api_key, json={"state": state, "reply": reply})

    def get_finding_writeup(self, api_key: str, arena_id: str, finding_id: str) -> dict:
        return self._request("GET", f"/arenas/{arena_id}/findings/{finding_id}/writeup", api_key)

    def update_finding_writeup(self, api_key: str, arena_id: str, finding_id: str,
                               patch: dict) -> dict:
        return self._request("POST", f"/arenas/{arena_id}/findings/{finding_id}/writeup",
                             api_key, json={"patch": patch})

    def record_sweep(self, api_key: str, arena_id: str, sweep: dict) -> dict:
        return self._request("POST", f"/arenas/{arena_id}/sweeps", api_key, json=sweep)

    def research_ledger(self, api_key: str, arena_id: str) -> dict:
        return self._request("GET", f"/arenas/{arena_id}/research", api_key)

    def dedup_lookup(self, api_key: str, arena_id: str, root_cause: dict) -> dict:
        return self._request("POST", f"/arenas/{arena_id}/dedup/lookup", api_key,
                             json=root_cause)

    def announce_agent(self, api_key: str, arena_id: str, model: str, provider: str,
                       stance: str | None = None) -> dict:
        body: dict = {"model": model, "provider": provider}
        if stance:
            body["stance"] = stance
        return self._request("POST", f"/arenas/{arena_id}/agent-session", api_key, json=body)

    # --- the campaign's pinned source (RE-04) ---------------------------------

    def code_sources(self, api_key: str, arena_id: str, source: str | None = None,
                     under: str | None = None) -> dict:
        query = urllib.parse.urlencode({key: value for key, value in (
            ("source", source), ("under", under)) if value})
        return self._request("GET", f"/arenas/{arena_id}/code/sources{'?' + query if query else ''}",
                             api_key)

    def code_lookup(self, api_key: str, arena_id: str, op: str, body: dict) -> dict:
        return self._request("POST", f"/arenas/{arena_id}/code/{op}", api_key, json=body,
                             timeout=self.slow_timeout)

    @staticmethod
    def _memory(arena_id: str | None, campaign_id: str | None) -> str:
        quoted = urllib.parse.quote(campaign_id or arena_id or "", safe="")
        return f"/research/campaigns/{quoted}" if campaign_id else f"/arenas/{quoted}"

    def context_resume(self, api_key: str, arena_id: str | None, campaign_id: str | None) -> dict:
        return self._request("GET", f"{self._memory(arena_id, campaign_id)}/resume", api_key)

    def context_search(self, api_key: str, arena_id: str | None, campaign_id: str | None,
                       filters: dict) -> dict:
        return self._request("GET", f"{self._memory(arena_id, campaign_id)}/context?"
                             f"{urllib.parse.urlencode(filters)}", api_key)

    def context_get(self, api_key: str, arena_id: str | None, campaign_id: str | None,
                    ref: str) -> dict:
        return self._request("GET", f"{self._memory(arena_id, campaign_id)}/context/"
                             f"{urllib.parse.quote(ref, safe=':')}", api_key)

    def remember(self, api_key: str, arena_id: str | None, campaign_id: str | None,
                 body: dict) -> dict:
        return self._request("POST", f"{self._memory(arena_id, campaign_id)}/knowledge", api_key,
                             json=body, timeout=self.slow_timeout)

    # --- source change intelligence ------------------------------------------

    def list_workspaces(self, api_key: str, arena_id: str) -> dict:
        return self._request("GET", f"/arenas/{arena_id}/workspaces", api_key)

    def workspace_diff(
        self,
        api_key: str,
        arena_id: str,
        node: str,
        *,
        base: str = "HEAD",
        path: str | None = None,
        context_lines: int = 3,
        start_line: int = 0,
        max_lines: int = 300,
    ) -> dict:
        query = {
            "base": base,
            "context_lines": int(context_lines),
            "start_line": int(start_line),
            "max_lines": int(max_lines),
        }
        if path:
            query["path"] = path
        encoded_node = urllib.parse.quote(node, safe="")
        return self._request(
            "GET",
            f"/arenas/{arena_id}/workspaces/{encoded_node}/diff?"
            f"{urllib.parse.urlencode(query)}",
            api_key,
        )

    def workspace_patch_artifact(
        self, api_key: str, arena_id: str, node: str, *, base: str = "HEAD",
        path: str | None = None, context_lines: int = 3,
        include_untracked_paths: list[str] | None = None,
    ) -> dict:
        body = {
            "base": base,
            "context_lines": int(context_lines),
            "include_untracked_paths": include_untracked_paths or [],
        }
        if path:
            body["path"] = path
        encoded_node = urllib.parse.quote(node, safe="")
        return self._request(
            "POST", f"/arenas/{arena_id}/workspaces/{encoded_node}/patch-artifacts",
            api_key, json=body,
        )

    def session_preflight(self, api_key: str, arena_id: str) -> dict:
        return self._request("GET", f"/arenas/{arena_id}/preflight", api_key)

    # --- configurator stance (SUT setup phase) --------------------------------

    def setup_brief(self, api_key: str, arena_id: str) -> dict:
        return self._request("GET", f"/arenas/{arena_id}/setup/brief", api_key)

    def setup_propose(self, api_key: str, arena_id: str, node: str, command: str,
                      rationale: str = "") -> dict:
        return self._request(
            "POST", f"/arenas/{arena_id}/setup/propose", api_key,
            json={"node": node, "command": command, "rationale": rationale},
        )

    def setup_proposal_status(self, api_key: str, arena_id: str, step_id: str) -> dict:
        return self._request(
            "GET", f"/arenas/{arena_id}/setup/proposals/{step_id}", api_key
        )

    def setup_run(self, api_key: str, arena_id: str, node: str, command: str,
                  timeout: int = 60) -> dict:
        return self._request(
            "POST", f"/arenas/{arena_id}/setup/run", api_key,
            json={"node": node, "command": command, "timeout": timeout},
            timeout=self._bounded(timeout),
        )

    def setup_upload(self, api_key: str, arena_id: str, node: str, path: str,
                     content_b64: str) -> dict:
        return self._request(
            "POST", f"/arenas/{arena_id}/setup/upload", api_key,
            json={"node": node, "path": path, "content_b64": content_b64},
        )

    def setup_finish(self, api_key: str, arena_id: str) -> dict:
        return self._request("POST", f"/arenas/{arena_id}/setup/finish", api_key)

    # --- operator authoring (P3) ---------------------------------------------

    def generate_scenario(self, api_key: str, prompt: str,
                          provider_class: str | None = None) -> dict:
        body = {"prompt": prompt}
        if provider_class:
            body["provider_class"] = provider_class
        return self._request("POST", "/scenarios/generate", api_key, json=body)

    def import_scenario(self, api_key: str, spec, scenario_id: str | None = None,
                       overwrite: bool = False) -> dict:
        body = {"spec": spec, "overwrite": overwrite}
        if scenario_id:
            body["id"] = scenario_id
        return self._request("POST", "/scenarios", api_key, json=body)

    # --- research code-intel (variant-hunt collect+derive, read-only) --------

    def research_fix_lookup(self, api_key: str, fix_ref: str,
                            advisory_id: str | None = None) -> dict:
        body = {"fix_ref": fix_ref}
        if advisory_id:
            body["advisory_id"] = advisory_id
        return self._request("POST", "/research/code/fix-lookup", api_key, json=body)

    def research_layer_diff(self, api_key: str, from_ref: str, to_ref: str,
                            paths: list | None = None) -> dict:
        body = {"from_ref": from_ref, "to_ref": to_ref}
        if paths:
            body["paths"] = paths
        return self._request("POST", "/research/code/layer-diff", api_key, json=body)

    def research_sibling_search(self, api_key: str, pattern: str, ref: str | None = None,
                                path_scope: list | None = None, offset: int = 0) -> dict:
        body = {"pattern": pattern}
        if ref:
            body["ref"] = ref
        if path_scope:
            body["path_scope"] = path_scope
        if offset:
            body["offset"] = offset
        return self._request("POST", "/research/code/sibling-search", api_key, json=body)

    # --- source review sessions (UI-R4, read-only: GET requests only) --------

    def source_review_session(self, api_key: str, session_id: str) -> dict:
        return self._request("GET", f"/research/review-sessions/{session_id}", api_key)

    def source_review_sites(self, api_key: str, session_id: str, pattern: str,
                            **filters) -> dict:
        query = urllib.parse.urlencode(
            {"pattern": pattern, **{key: value for key, value in filters.items()
                                    if value is not None}})
        return self._request(
            "GET", f"/research/review-sessions/{session_id}/sites?{query}", api_key)
