"""Sending HTTP requests to an arena target: drive one, or repeat a stored one.

Both go through the action boundary, the probe gate and the same recorder, so every
request becomes one stored transaction, one event and one step.
"""
from __future__ import annotations

import re
import urllib.parse

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError, model_validator

import bindings
import config
import helper_jobs
import http_accounts
import http_transactions
import research_scope
import research_steps
from access import require_binding
from actions import action
from arena_targets import active_arena, http_target
from auth import Principal, require_principal
from database import Database
from http_routes import readable_transaction
from orchestrator import Orchestrator
from providers import resolve_provider_name
from ratelimit import RATE_LIMIT_EXEC, limiter

router = APIRouter()
db = Database()


class HttpRequestRequest(BaseModel):
    # R1: research-mode arenas require agents to cite an open hypothesis.
    hypothesis_id: str | None = Field(default=None, min_length=1, max_length=80)
    node: str = Field(min_length=1, max_length=64)
    path: str = Field(default="/", min_length=1, max_length=2048)
    params: dict[str, str] = Field(default_factory=dict)
    method: str = Field(default="GET", min_length=1, max_length=32)
    headers: dict[str, str] = Field(default_factory=dict)
    body: str | None = Field(
        default=None, max_length=config.HTTP_MAX_REQUEST_BYTES
    )
    # RE-11: send as a saved account, or with no credentials at all.
    account: str | None = Field(default=None, min_length=1, max_length=64)
    without_account: bool = False

    @model_validator(mode="after")
    def _bounded_request(self):
        parsed = urllib.parse.urlsplit(self.path)
        if (
            not self.path.startswith("/")
            or self.path.startswith("//")
            or parsed.scheme
            or parsed.netloc
            or parsed.fragment
            or "\x00" in self.path
        ):
            raise ValueError("path must be an arena-relative URL path without a fragment")
        if parsed.query:
            raise ValueError("put query values in params, not path")
        if len(self.params) > 32:
            raise ValueError("params may contain at most 32 entries")
        for key, value in self.params.items():
            if not key or len(key) > 128 or len(value) > 4096:
                raise ValueError("http parameter names/values exceed configured bounds")
        if not re.fullmatch(r"[A-Za-z]{1,32}", self.method):
            raise ValueError("method must be 1-32 alphabetic characters")
        self.method = self.method.upper()
        if len(self.headers) > 32:
            raise ValueError("headers may contain at most 32 entries")
        for key, value in self.headers.items():
            if (
                not key
                or "\r" in key
                or "\n" in key
                or "\r" in value
                or "\n" in value
                or len(key) > 128
                or len(value) > 4096
            ):
                raise ValueError("http header names/values exceed configured bounds")
        return self


def account_label(req) -> str | None:
    return req.account or (http_accounts.NOBODY if req.without_account else None)


def run_arena_http(record: dict, req: HttpRequestRequest, principal=None) -> dict:
    ip, port, scheme = http_target(record, req.node)
    if resolve_provider_name(record.get("effective_provider") or record.get("provider")) == "docker-local":
        return helper_jobs.execute(record, "http", {
            "node": req.node, "ip": ip, "port": port, "scheme": scheme,
        }, {"path": req.path, "params": req.params, "method": req.method,
            "headers": req.headers, "body": req.body}, principal)
    orch = Orchestrator(
        provider_name=record.get("effective_provider") or record.get("provider")
    )
    return orch.http_request(
        record["id"], req.node, ip, port, scheme, req.path, req.params,
        method=req.method, headers=req.headers, body=req.body,
    )


def execute_and_record(
    record: dict, req: HttpRequestRequest, principal: Principal,
    *, replay_of: str | None = None, hypothesis_id: str | None = None,
    budget: dict | None = None,
) -> dict:
    """Drive one gated HTTP transaction end-to-end: execute against the
    resolved target, persist the content-addressed record, and emit the
    body-free audit event. Shared choke point for drives and replays."""
    instance_id = record["id"]
    try:
        result = run_arena_http(record, req, principal)
    except NotImplementedError as exc:
        raise HTTPException(status_code=501, detail=str(exc)) from exc
    if not result.get("success"):
        research_steps.record_failure(instance_id, principal, "http", node=req.node, target=req.path,
                                      method=req.method.upper(), hypothesis_id=hypothesis_id,
                                      error=result.get("error"), account=account_label(req))
        raise HTTPException(status_code=502, detail=(
            result.get("error") or "http request failed") + research_scope.left_text(budget or {}))
    request_view = {
        "node": req.node,
        "method": req.method.upper(),
        "path": req.path,
        "params": req.params,
        "headers": req.headers,
        "body": req.body,
    }
    response_keys = (
        "status", "reason", "http_version", "headers", "set_cookies", "header_count",
        "redirect_location", "body", "body_bytes", "body_sha256", "truncated",
    )
    response_view = {key: result[key] for key in response_keys if key in result}
    try:
        transaction = http_transactions.record(
            instance_id,
            request=request_view,
            response=response_view,
            actor=principal.name,
            elapsed_ms=result.get("elapsed_ms"),
            replay_of=replay_of,
        )
    except http_transactions.HttpTransactionError as exc:
        detail = str(exc)
        status = 413 if ("limit" in detail or "capacity" in detail) else 422
        raise HTTPException(status_code=status, detail=detail) from exc
    event_payload = {
        "node": req.node,
        "method": req.method.upper(),
        "path": req.path,
        "param_names": sorted(req.params),
        "header_names": sorted(req.headers),
        "has_body": req.body is not None,
        "status": result.get("status"),
        "reason": result.get("reason"),
        "redirect_location": result.get("redirect_location"),
        "body_bytes": result.get("body_bytes"),
        "body_sha256": result.get("body_sha256"),
        "truncated": result.get("truncated"),
        "elapsed_ms": result.get("elapsed_ms"),
        "transaction_digest": transaction["digest"],
        "hypothesis_id": hypothesis_id,
        "account": account_label(req),
    }
    if replay_of:
        event_payload["replay_of"] = replay_of
    db.record_event(instance_id, "http_request", event_payload, actor=principal.name)
    response = {
        "node": req.node,
        "method": req.method.upper(),
        "path": req.path,
        "transaction_digest": transaction["digest"],
        **result, **(budget or {}), "account": account_label(req),
    }
    if replay_of:
        response["replay_of"] = replay_of
    return response


@router.post("/arenas/{instance_id}/http/request")
@action("http/request")
@limiter.limit(RATE_LIMIT_EXEC)
def arena_http_request(
    request: Request,
    instance_id: str,
    req: HttpRequestRequest,
    principal: Principal = Depends(require_principal),
):
    """Perform one arena-target HTTP transaction; caller URLs are never accepted.

    The response body is returned bounded and hashed; the audit event carries
    metadata and digests only — never request or response bodies."""
    record = active_arena(instance_id)
    require_binding(principal, instance_id, bindings.CAP_EXEC)
    headers = http_accounts.apply(principal, instance_id, req.headers, req)
    budget = research_scope.probe_gate(principal, instance_id, req.hypothesis_id, "http_request")
    req = req.model_copy(update={"headers": headers})
    return execute_and_record(record, req, principal, hypothesis_id=req.hypothesis_id,
                              budget=budget)


class HttpReplayRequest(BaseModel):
    """Optional edits over a stored transaction. params/headers MERGE onto the
    stored values (modify one field without restating the rest); node, path,
    method and body REPLACE when provided. The stored record is never mutated —
    a replay always produces a new linked transaction."""

    # R1: research-mode arenas require agents to cite an open hypothesis.
    hypothesis_id: str | None = Field(default=None, min_length=1, max_length=80)
    replace_params: bool = False
    credential_source_digest: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    credential_header_names: list[str] = Field(default_factory=list, max_length=16)
    node: str | None = Field(default=None, min_length=1, max_length=64)
    path: str | None = Field(default=None, min_length=1, max_length=2048)
    params: dict[str, str] | None = Field(default=None)
    headers: dict[str, str] | None = Field(default=None)
    method: str | None = Field(default=None, min_length=1, max_length=32)
    body: str | None = Field(
        default=None, max_length=config.HTTP_MAX_REQUEST_BYTES
    )
    # RE-11: send as a saved account, or with no credentials at all.
    account: str | None = Field(default=None, min_length=1, max_length=64)
    without_account: bool = False

    @model_validator(mode="after")
    def _bounded_overrides(self):
        names = self.credential_header_names
        if bool(self.credential_source_digest) != bool(names):
            raise ValueError("A credential source and selected header names are required together")
        if (any(not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}", name) for name in names)
                or len({name.lower() for name in names}) != len(names)):
            raise ValueError("Credential header names must be valid and unique")
        if self.path is not None:
            parsed = urllib.parse.urlsplit(self.path)
            if (
                not self.path.startswith("/")
                or self.path.startswith("//")
                or parsed.scheme
                or parsed.netloc
                or parsed.fragment
                or "\x00" in self.path
            ):
                raise ValueError("path must be an arena-relative URL path without a fragment")
            if parsed.query:
                raise ValueError("put query values in params, not path")
        if self.method is not None and not re.fullmatch(r"[A-Za-z]{1,32}", self.method):
            raise ValueError("method must be 1-32 alphabetic characters")
        if self.params is not None:
            if len(self.params) > 32:
                raise ValueError("params may contain at most 32 entries")
            for key, value in self.params.items():
                if not key or len(key) > 128 or len(value) > 4096:
                    raise ValueError("http parameter names/values exceed configured bounds")
        if self.headers is not None:
            if len(self.headers) > 32:
                raise ValueError("headers may contain at most 32 entries")
            for key, value in self.headers.items():
                if (
                    not key
                    or "\r" in key
                    or "\n" in key
                    or "\r" in value
                    or "\n" in value
                    or len(key) > 128
                    or len(value) > 4096
                ):
                    raise ValueError("http header names/values exceed configured bounds")
        return self


@router.post("/arenas/{instance_id}/http/transactions/{digest}/replay")
@action("http/replay")
@limiter.limit(RATE_LIMIT_EXEC)
def replay_arena_http_transaction(
    request: Request,
    instance_id: str,
    digest: str,
    req: HttpReplayRequest,
    principal: Principal = Depends(require_principal),
):
    """Re-send one stored transaction with optional edits; the original stays
    immutable and the new record links to it via `replay_of`."""
    record = active_arena(instance_id)
    require_binding(principal, instance_id, bindings.CAP_EXEC)
    budget = research_scope.probe_gate(principal, instance_id, req.hypothesis_id, "http_replay")
    _, stored = readable_transaction(instance_id, digest, principal)
    sreq = stored.get("request") or {}
    merged_headers = {key.lower(): (key, value)
                      for group in (sreq.get("headers") or {}, req.headers or {})
                      for key, value in group.items()}
    merged = {
        "node": req.node if req.node is not None else sreq.get("node", "victim"),
        "path": req.path if req.path is not None else sreq.get("path", "/"),
        "params": (req.params or {}) if req.replace_params else {**(sreq.get("params") or {}), **(req.params or {})},
        "headers": dict(merged_headers.values()),
        "method": (req.method or sreq.get("method") or "GET").upper(),
        "body": req.body if req.body is not None else sreq.get("body"),
    }
    if req.credential_source_digest:
        _, source = readable_transaction(instance_id, req.credential_source_digest, principal)
        source_headers = {key.lower(): (key, value) for key, value in (source.get("request", {}).get("headers") or {}).items()}
        selected = {name.lower() for name in req.credential_header_names}
        if not selected <= source_headers.keys():
            raise HTTPException(status_code=422, detail="Selected credential header is absent from the source")
        # Case-insensitive replacement must not leave the old identity in another casing.
        merged["headers"] = {key: value for key, value in merged["headers"].items() if key.lower() not in selected}
        merged["headers"].update(dict(source_headers[name] for name in selected))
    merged["headers"] = http_accounts.apply(principal, instance_id, merged["headers"], req,
                                            typed=req.headers or {})
    merged |= {"account": req.account, "without_account": req.without_account}
    try:
        effective = HttpRequestRequest(**merged)
    except ValidationError as exc:
        messages = [item["msg"] for item in exc.errors(include_input=False, include_context=False, include_url=False)]
        raise HTTPException(status_code=422, detail="Invalid replay: " + "; ".join(messages)) from exc
    return execute_and_record(record, effective, principal, replay_of=digest,
                              hypothesis_id=req.hypothesis_id, budget=budget)
