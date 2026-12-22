"""Confined PoC jobs: submit, read, wait and cancel (ADR-0014)."""
from __future__ import annotations

import re
import threading
import time
import uuid
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator, model_validator

import bindings
import config
import poc_execution
import research_scope
from access import require_binding
from arena_targets import active_arena, http_target, transfer_foothold, transfer_path
from auth import Principal, require_principal
from database import Database
from orchestrator import Orchestrator
from ratelimit import RATE_LIMIT_EXEC, limiter
from tasks import run_poc_job
from timeutil import db_now

router = APIRouter()
db = Database()

FINISHED = frozenset({"succeeded", "failed", "timed_out", "cancelled"})
# Below the 60 s after which common MCP clients give up on a call.
MAX_WAIT_SECONDS = 45
POLL_SECONDS = 0.25
MAX_WAITERS = 12
_waiters = threading.BoundedSemaphore(MAX_WAITERS)


class PocJobRequest(BaseModel):
    # R1: research-mode arenas require agents to cite an open hypothesis.
    hypothesis_id: str | None = Field(default=None, min_length=1, max_length=80)
    source: str = Field(min_length=1, max_length=config.POC_MAX_SOURCE_BYTES)
    target_node: str | None = Field(default=None, min_length=1, max_length=64)
    transfer_files: list[str] = Field(
        default_factory=list, max_length=config.POC_MAX_TRANSFER_FILES
    )
    timeout_seconds: int = Field(default=30, ge=1, le=config.POC_MAX_TIMEOUT_SECONDS)
    memory_mb: int = Field(default=128, ge=32, le=256)
    cpu_millis: int = Field(default=500, ge=100, le=1000)
    pids: int = Field(default=32, ge=8, le=128)
    workspace_bytes: int = Field(default=8 * 1024 * 1024, ge=1024 * 1024, le=16 * 1024 * 1024)
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=128)
    token_budget: int | None = Field(default=None, ge=1)
    cost_budget_usd: float | None = Field(default=None, gt=0)
    # RE-03: answer with the result when it is ready within this many seconds.
    wait_seconds: int = Field(default=0, ge=0, le=MAX_WAIT_SECONDS)

    @model_validator(mode="after")
    def reject_unenforceable_model_budgets(self):
        if self.token_budget is not None or self.cost_budget_usd is not None:
            raise ValueError("token/cost caps cannot be enforced for a confined PoC job")
        return self

    @field_validator("transfer_files")
    @classmethod
    def validate_transfer_files(cls, values):
        normalized = [poc_execution.safe_relative_path(value) for value in values]
        if len(set(normalized)) != len(normalized):
            raise ValueError("selected transfer file paths must be unique")
        return normalized


def wait_for(job_id: str, seconds: int) -> dict:
    """The job once it finished, or as it is after ``seconds``. A waiter holds a worker
    thread, so only a few may wait; the others are answered at once."""
    if not _waiters.acquire(blocking=False):
        return db.get_poc_job(job_id)
    try:
        until = time.monotonic() + seconds
        while True:
            job = db.get_poc_job(job_id)
            if job["state"] in FINISHED or time.monotonic() >= until:
                return job
            time.sleep(POLL_SECONDS)
    finally:
        _waiters.release()


def _answer(job: dict, *, include_result: bool) -> dict:
    view = {"job": poc_execution.public_job(job, include_result=include_result)}
    if job["state"] not in FINISHED:
        view["next"] = (f"The job is {job['state']}. Call poc_result with wait_seconds "
                        f"(up to {MAX_WAIT_SECONDS}): it answers as soon as the job finishes.")
    return view


def owned_job(instance_id: str, job_id: str, principal: Principal) -> dict:
    job = db.get_poc_job(job_id)
    if job is None or job["arena_id"] != instance_id:
        raise HTTPException(status_code=404, detail="PoC job not found in this arena")
    require_binding(principal, instance_id, bindings.CAP_EXEC)
    if principal.role == "agent" and job["principal"] != principal.name:
        raise HTTPException(status_code=403, detail="PoC job belongs to another principal")
    return job


@router.post("/arenas/{instance_id}/poc-jobs", status_code=202)
@limiter.limit(RATE_LIMIT_EXEC)
def create_poc_job(
    request: Request,
    instance_id: str,
    req: PocJobRequest,
    principal: Principal = Depends(require_principal),
):
    """Submit immutable Python source for worker-owned confined execution."""
    record = active_arena(instance_id)
    binding = require_binding(principal, instance_id, bindings.CAP_EXEC)
    provider_name = record.get("effective_provider") or record.get("provider")
    if provider_name != "docker-local":
        raise HTTPException(
            status_code=501,
            detail=f"confined PoC execution is unsupported on provider {provider_name!r}",
        )
    key = req.idempotency_key or request.headers.get("Idempotency-Key")
    if not key or not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", key):
        raise HTTPException(status_code=422, detail="an 8-128 character Idempotency-Key is required")
    budget = research_scope.probe_gate(principal, instance_id, req.hypothesis_id, "poc_job")

    orch = Orchestrator(provider_name=provider_name)
    files = []
    if req.transfer_files:
        foothold = transfer_foothold(record, None)
        for path in req.transfer_files:
            try:
                content = orch.read_transfer_file(instance_id, foothold, transfer_path(path))
            except (NotImplementedError, ValueError) as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            files.append({"path": path, "content": content})
    try:
        payload, input_digest = poc_execution.canonical_payload(req.source, files)
    except ValueError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc

    target_policy = None
    if req.target_node:
        ip, port, scheme = http_target(record, req.target_node)
        target_policy = {
            "mode": "fixed_http_relay/v1", "node": req.target_node,
            "ip": ip, "port": port, "scheme": scheme,
            "raw_tcp": "unsupported", "redirects": "not_followed",
        }
    limits = {
        "timeout_seconds": req.timeout_seconds, "memory_mb": req.memory_mb,
        "cpu_millis": req.cpu_millis, "pids": req.pids,
        "workspace_bytes": req.workspace_bytes,
        "stdout_bytes": config.POC_MAX_OUTPUT_BYTES,
        "stderr_bytes": config.POC_MAX_OUTPUT_BYTES,
        "artifact_bytes": config.POC_MAX_ARTIFACT_BYTES,
        "artifact_count": config.POC_MAX_ARTIFACTS,
    }
    expires_at = datetime.fromisoformat(record["expires_at"]) if record.get("expires_at") else None
    deadline = db_now() + timedelta(seconds=req.timeout_seconds + 60)
    if expires_at is not None:
        deadline = min(deadline, expires_at)
    try:
        job, created = db.create_poc_job(
            job_id=str(uuid.uuid4()), arena_id=instance_id,
            principal=principal.name, principal_role=principal.role,
            binding_stance=binding.get("stance") if binding else None,
            idempotency_key=key, input_digest=input_digest, payload=payload,
            runner_image=config.POC_RUNNER_IMAGE, target_node=req.target_node,
            target_policy=target_policy, limits=limits, deadline=deadline,
            max_arena_jobs=config.POC_MAX_ARENA_JOBS,
            max_global_jobs=config.POC_MAX_GLOBAL_JOBS,
        )
    except ValueError as exc:
        detail = str(exc)
        raise HTTPException(status_code=409, detail=detail) from exc
    if created:
        db.record_event(
            instance_id, "poc_job_submitted",
            {
                "job_id": job["id"], "input_digest": input_digest,
                "target_node": req.target_node, "file_digests": [f["sha256"] for f in payload["files"]],
                "limits": limits, "hypothesis_id": req.hypothesis_id,
            }, actor=principal.name,
        )
    if job["state"] == "queued":
        run_poc_job.delay(job["id"])
    if req.wait_seconds:
        job = wait_for(job["id"], req.wait_seconds)
    return {"created": created, **_answer(job, include_result=job["state"] in FINISHED), **budget}


@router.get("/arenas/{instance_id}/poc-jobs")
def list_poc_jobs(instance_id: str, principal: Principal = Depends(require_principal)):
    if not db.get_deployment(instance_id):
        raise HTTPException(status_code=404, detail="Arena not found")
    require_binding(principal, instance_id, bindings.CAP_EXEC)
    jobs = db.list_poc_jobs(instance_id)
    if principal.role == "agent":
        jobs = [job for job in jobs if job["principal"] == principal.name]
    return {"jobs": [poc_execution.public_job(job) for job in jobs]}


@router.get("/arenas/{instance_id}/poc-jobs/{job_id}")
def get_poc_job(instance_id: str, job_id: str,
                wait_seconds: int = Query(default=0, ge=0, le=MAX_WAIT_SECONDS),
                principal: Principal = Depends(require_principal)):
    """The job and its result; ``wait_seconds`` holds the answer until it finishes."""
    job = owned_job(instance_id, job_id, principal)
    if wait_seconds and job["state"] not in FINISHED:
        wait_for(job_id, wait_seconds)
        job = owned_job(instance_id, job_id, principal)  # access may have ended meanwhile
    return _answer(job, include_result=True)


@router.post("/arenas/{instance_id}/poc-jobs/{job_id}/cancel")
@limiter.limit(RATE_LIMIT_EXEC)
def cancel_poc_job(request: Request, instance_id: str, job_id: str,
                   principal: Principal = Depends(require_principal)):
    owned_job(instance_id, job_id, principal)
    job = db.request_cancel_poc_job(job_id)
    db.record_event(instance_id, "poc_job_cancel_requested",
                    {"job_id": job_id, "state": job["state"]}, actor=principal.name)
    return {"job": poc_execution.public_job(job)}
