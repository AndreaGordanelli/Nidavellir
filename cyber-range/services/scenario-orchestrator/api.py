"""
FastAPI REST Layer - Production Architecture (Redis/Celery)
"""
from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile, WebSocket
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
import logging
import base64
import asyncio
import difflib
import hashlib
import time
import json
import os
import re
import shlex
import subprocess
import uuid
import sys
import urllib.parse
import yaml
from datetime import datetime, timedelta, timezone

from timeutil import db_now, to_db
from pathlib import PurePosixPath
from typing import Literal
from sqlalchemy.exc import IntegrityError

import requests

import bindings
import build_planner
import catalog
import config
import database
import dockerfile_synth
import evidence_artifact
import event_visibility
import research_digest
import research_integrity
import research_routes
import research_scope
import eval_export
import eval_model_driver
import generator
import http_transactions
import http_comparisons
import helper_jobs
import image_check
import images
import lifecycle_manifest
import model_chat
import model_headers
import model_verify
import netguard
import oci_intake
import poc_execution
import repo_introspect
import research_code
import research_session
import source_review
import scenarios
import scoring
import setup_phase
import setup_proposer
import source_bundle
import validators
import validation_evidence
import evidence_review
import finding_groups
import actions
import otlp
import activity
import board
import copilot
import spans
import streams
from redaction import redact
import telemetry
from actions import action
import vulhub_import
from access import (
    OPERATOR_ROLES,
    require_arena_member as _require_arena_member,
    require_binding as _require_binding,
    require_operator as _require_operator,
)
from auth import (
    Principal,
    ensure_bootstrap_key,
    generate_api_key,
    hash_api_key,
    require_principal,
)
from database import LIVE_STATES, AgentDeployRefused, Database, ExtendRefused, StopDenied
from orchestrator import Orchestrator
from providers import (
    available_providers,
    default_provider_name,
    get_provider,
    infra_class_of,
    resolve_provider_name,
)
from scenario_spec import ScenarioSpec, normalize_cwe, normalized_nodes, topology_view
from states import IllegalTransition, LabStatus
from tasks import (OPEN_EGRESS_ACK_EVENT, capture_source_review, deploy_lab, destroy_lab,
                   reclaim_orphan,
                   enqueue_evaluation, is_open_egress, reset_arena, run_forward_stream,
                   run_poc_job)
from config import validate_config
from migrate import SchemaDriftError



telemetry.configure_logging("api")  # OBS-07: structured logs with request IDs
logger = logging.getLogger("API")

try:
    validate_config()
    logger.info("✅ Configuration validation passed")
except ValueError as e:
    logger.error(f"❌ Configuration error: {e}")
    logger.error("Fix your .env file or environment variables before starting")
    sys.exit(1)

app = FastAPI(title="Cyber Range Orchestrator")
try:
    db = Database()
except SchemaDriftError as e:
    # FR-01: never serve against a schema the code does not expect.
    logger.error(f"❌ Refusing to start: {e}")
    sys.exit(1)
ensure_bootstrap_key(db)

# Rate limiting (SECURITY #7): caps how fast one client can burn worker slots
# and cloud quota. Keyed by remote address until per-user quotas land (Phase 3).
# Tests disable it via RATE_LIMIT_ENABLED=false.
limiter = Limiter(
    key_func=get_remote_address,
    enabled=os.getenv("RATE_LIMIT_ENABLED", "true").lower() == "true",
)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


@app.exception_handler(StopDenied)
async def system_stop_denied_handler(_request: Request, exc: StopDenied):
    return Response(content=json.dumps({"detail": str(exc)}), status_code=423,
                    media_type="application/json")


@app.middleware("http")
async def durable_budget_boundary(request: Request, call_next):
    """OBS-02: declared actions (``@action``) run through ``actions.run``."""
    found = actions.match(app, request.scope)
    if found is None:
        if (request.method == "POST" and request.url.path.endswith("/poc-jobs")
                and (request.headers.get("X-Token-Budget")
                     or request.headers.get("X-Cost-Budget"))):
            return Response(content=json.dumps({
                "detail": "token/cost caps cannot be enforced for this driver"
            }), status_code=422, media_type="application/json")
        return await call_next(request)
    spec, params = found
    return await actions.run(
        request, call_next, spec=spec, arena_id=params["instance_id"], db=db,
        authorize=lambda name, arena, capability: _require_binding(
            Principal(name, "agent"), arena, capability),
    )

@app.middleware("http")
async def request_context(request: Request, call_next):
    """OBS-07: request ID (accepted or minted, returned), log context, latency."""
    rid = telemetry.accept_request_id(request.headers.get("X-Request-ID"))
    tokens = [telemetry.REQUEST_ID.set(rid)]
    arena = request.url.path.split("/")[2] if request.url.path.startswith("/arenas/") else None
    if arena:
        tokens.append(telemetry.ARENA_ID.set(arena))
    started = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        response.headers["X-Request-ID"] = rid
        return response
    finally:
        route = getattr(request.scope.get("route"), "path", None) or "unmatched"
        telemetry.observe_http(route, request.method, status, time.perf_counter() - started)
        for token in reversed(tokens):
            token.var.reset(token)


RATE_LIMIT_DEPLOY = os.getenv("RATE_LIMIT_DEPLOY", "10/minute")
RATE_LIMIT_DESTROY = os.getenv("RATE_LIMIT_DESTROY", "30/minute")
# Exec runs in an agent loop → more frequent than deploy/destroy.
RATE_LIMIT_EXEC = os.getenv("RATE_LIMIT_EXEC", "120/minute")
# Cap exec output returned over the API (the provider caps harder at source).
EXEC_OUTPUT_CAP = 16384
# Setup-step output persisted in the `setup_step` event (the configurator console).
# Smaller than EXEC — these accumulate one per step across a setup session.
SETUP_OUTPUT_CAP = 4000


@app.get("/metrics")
def metrics(request: Request):
    """OBS-07: Prometheus text exposition. Operator/admin key, or the bearer
    token in ``NIDAVELLIR_METRICS_TOKEN`` for a scraper on the internal network."""
    import hmac  # noqa: PLC0415

    token = os.getenv("NIDAVELLIR_METRICS_TOKEN", "")
    bearer = request.headers.get("Authorization", "")
    allowed = bool(token) and hmac.compare_digest(bearer, f"Bearer {token}")
    if not allowed:
        from auth import hash_api_key  # noqa: PLC0415

        key = request.headers.get("X-API-Key")
        record = db.get_api_key(hash_api_key(key)) if key else None
        if record is None:
            raise HTTPException(status_code=401, detail="authentication required")
        if record["role"] not in OPERATOR_ROLES:
            raise HTTPException(status_code=403, detail="operator or admin role required")
    import readiness  # noqa: PLC0415

    try:
        client = readiness.redis_client()
        depths = {"celery": int(client.llen("celery"))}
    except Exception:  # noqa: BLE001 - metrics degrade, never fail
        client, depths = None, {}
    counts = db.telemetry_counts()
    body = telemetry.render(redis_client=client, queue_depths=depths, **counts)
    return Response(content=body, media_type="text/plain; version=0.0.4")


@app.get("/health")
def health():
    """Unauthenticated liveness probe: the process answers (FR-07)."""
    return {"status": "ok"}


@app.get("/ready")
def ready():
    """Unauthenticated readiness probe (FR-07, B12): database, Redis and — for
    docker-local outside mock mode — a recent worker heartbeat. 503 otherwise.
    Reasons are short type names; no URLs or credentials are returned."""
    import readiness  # noqa: PLC0415

    mock = os.getenv("MOCK_MODE", "false").lower() == "true"
    ok, checks = readiness.check_readiness(
        db.ping, readiness.redis_client,
        require_worker=readiness.heartbeat_required(resolve_provider_name(None), mock))
    return Response(content=json.dumps({"status": "ready" if ok else "not_ready",
                                        "checks": checks}),
                    status_code=200 if ok else 503, media_type="application/json")

# Friendly names end up in logs, the UI, and (truncated) in cloud resource
# names — keep them to a safe slug. Scenario ids are additionally checked
# against the registry, which is also the path-traversal boundary.
INSTANCE_NAME_PATTERN = r"^[a-z0-9][a-z0-9-]{0,39}$"
ENGAGEMENT_PURPOSES = frozenset({"benchmark", "discovery", "calibration", "research"})
ENGAGEMENT_PARTICIPANT_MODES = frozenset({"operator", "agent", "mixed"})


class EngagementIntentRequest(BaseModel):
    """Optional GUI intent shared by every deployment request.

    Compatibility clients may omit it. When present, the API validates and
    records it as immutable audit context; it does not override scenario or
    provider policy.
    """
    # PF-02 (#22): a scenario with `requires.egress: open` reaches host services on
    # non-loopback addresses (docs/SECURITY.md); only an operator can deploy one,
    # and only by acknowledging that here. The acknowledgement is audited.
    acknowledge_open_egress: bool = False


    # ADR-0021: the campaign that owns what this arena finds. Joined at launch.
    campaign_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    engagement_purpose: str | None = Field(default=None, max_length=32)
    participant_mode: str | None = Field(default=None, max_length=16)
    engagement_time_box_seconds: int | None = Field(
        default=None,
        ge=300,
        le=86400,
    )
    token_budget: int | None = Field(default=None, ge=1)
    cost_budget_usd: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def reject_unenforceable_model_budgets(self):
        if self.token_budget is not None or self.cost_budget_usd is not None:
            raise ValueError("token/cost caps cannot be enforced for an external agent driver")
        return self

    @field_validator("engagement_purpose")
    @classmethod
    def engagement_purpose_must_be_known(cls, value: str | None) -> str | None:
        if value is not None and value not in ENGAGEMENT_PURPOSES:
            raise ValueError(
                "engagement_purpose must be benchmark, discovery, calibration, or research"
            )
        return value

    @field_validator("participant_mode")
    @classmethod
    def participant_mode_must_be_known(cls, value: str | None) -> str | None:
        if value is not None and value not in ENGAGEMENT_PARTICIPANT_MODES:
            raise ValueError("participant_mode must be operator, agent, or mixed")
        return value


def _engagement_expires_at(request_model: EngagementIntentRequest) -> datetime:
    if request_model.engagement_time_box_seconds is not None:
        return db_now() + timedelta(seconds=request_model.engagement_time_box_seconds)
    return db_now() + timedelta(minutes=config.LAB_TTL_MINUTES)


def _record_engagement_intent(
    instance_id: str,
    request_model: EngagementIntentRequest,
    principal: Principal,
    *,
    source: str,
) -> None:
    if request_model.campaign_id is not None:
        research_scope.join(instance_id, request_model.campaign_id, source="launch",
                            actor=principal.name)
    if request_model.engagement_purpose is None:
        return
    db.record_event(
        instance_id,
        "engagement_intent",
        {
            "schema": "nidavellir.engagement-intent/v1",
            "purpose": request_model.engagement_purpose,
            "source": source,
            "participant_mode": request_model.participant_mode or "unspecified",
            "time_box_seconds": request_model.engagement_time_box_seconds,
            "containment": "provider_enforced",
            "monitoring": "automatic",
            "scoring": "automatic",
        },
        actor=principal.name,
    )


def _record_lifecycle_recipe(
    deployment_id: str,
    *,
    scenario_name: str,
    scenario_config: dict,
    requested_provider: str | None,
    expires_at: datetime,
    target_manifest: dict | None = None,
    setup: dict | None = None,
) -> dict:
    lifecycle = scenario_config.get("lifecycle") or {}
    recipe = lifecycle_manifest.build_recipe(
        scenario=scenario_config,
        scenario_name=scenario_name,
        requested_provider=requested_provider,
        effective_provider=resolve_provider_name(requested_provider),
        target_manifest=target_manifest,
        expires_at=expires_at.isoformat(),
        readiness=lifecycle.get("readiness"),
        seed=lifecycle.get("seed"),
        setup=setup,
    )
    db.save_lifecycle_recipe(deployment_id, recipe)
    db.record_event(
        deployment_id,
        "lifecycle_recipe",
        lifecycle_manifest.public_recipe(recipe),
        actor="api",
    )
    return recipe


class DeployRequest(EngagementIntentRequest):
    scenario: str = Field(min_length=1, max_length=64)
    instance_id: str = Field(  # the user's friendly name, not the system UUID
        pattern=INSTANCE_NAME_PATTERN,
        description="Lowercase letters, digits and hyphens; max 40 chars",
    )
    # Optional per-request deployment backend; None -> the install default
    # (RANGE_PROVIDER / MOCK_MODE on the worker).
    provider: str | None = Field(default=None, max_length=32)

    @field_validator("scenario")
    @classmethod
    def scenario_must_be_registered(cls, value: str) -> str:
        if not scenarios.is_valid_scenario_id(value):
            raise ValueError(
                "invalid scenario id (lowercase letters, digits, '-' and '_' only)"
            )
        if value not in scenarios.scenario_ids():
            raise ValueError(f"unknown scenario '{value}' — see GET /scenarios")
        return value

    @field_validator("provider")
    @classmethod
    def provider_must_exist(cls, value: str | None) -> str | None:
        if value is not None and value not in available_providers():
            raise ValueError(
                f"unknown provider '{value}' — see GET /providers"
            )
        return value


class ResetRequest(BaseModel):
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=128)


def _check_provider_compatibility(scenario_id: str, provider_name: str | None):
    """Reject vm-scenarios on container backends (and vice versa) up front.

    An unspecified provider resolves to the active default so the check still
    runs — previously a ``None`` provider skipped validation entirely, letting
    an incompatible deploy queue and then fail asynchronously in the Celery
    OpenTofu/Docker step, which is opaque to the operator."""
    resolved = provider_name or default_provider_name()
    if resolved not in available_providers():
        return  # an unknown provider surfaces a clear error later at get_provider()
    meta = next((s for s in scenarios.list_scenarios() if s["id"] == scenario_id), None)
    if meta is None:
        return  # an unknown scenario id is rejected downstream (404)
    needed = meta["provider_class"]
    offered = infra_class_of(resolved)
    if needed != "any" and offered not in ("any", needed):
        raise HTTPException(
            status_code=422,
            detail=(
                f"Scenario '{scenario_id}' requires {needed}-class "
                f"infrastructure but provider '{resolved}' "
                f"provides {offered}"
            ),
        )


class CustomArenaRequest(EngagementIntentRequest):
    """Build a custom arena from curated catalog picks (manual scenario creator).

    Supports **multiple attack machines** (P1-7): pass ``attackers`` (a list); the
    legacy single ``attacker`` field is still accepted and merged in for
    backward compatibility."""

    instance_id: str = Field(pattern=INSTANCE_NAME_PATTERN)
    attackers: list[str] = Field(default_factory=list, max_length=8)
    attacker: str | None = Field(default=None, max_length=64)
    victims: list[str] = Field(min_length=1, max_length=8)
    # Custom arenas are container topologies → docker-local by default.
    provider: str | None = Field(default="docker-local", max_length=32)

    @model_validator(mode="after")
    def _merge_attackers(self) -> "CustomArenaRequest":
        merged = ([self.attacker] if self.attacker else []) + list(self.attackers)
        seen, out = set(), []
        for a in merged:
            if a and a not in seen:
                seen.add(a)
                out.append(a)
        if not out:
            raise ValueError("pick at least one attacker image")
        self.attackers = out
        return self

    @field_validator("provider")
    @classmethod
    def provider_must_exist(cls, value: str | None) -> str | None:
        if value is not None and value not in available_providers():
            raise ValueError(f"unknown provider '{value}' — see GET /providers")
        return value


@app.get("/scenarios")
def list_scenarios(principal: Principal = Depends(require_principal)):
    """Registry of deployable scenarios (id + display metadata + source)."""
    return {"scenarios": scenarios.list_scenarios()}


# --- scenario authoring & import (Classic-range track A, P1-7) ---------------
# A scenario can be brought IN as a reusable pack (not just dropped on disk):
# `POST /scenarios` validates a v3 spec and persists it under SCENARIOS_DIR;
# `POST /scenarios/preview` is a no-deploy dry-run (validate + topology) backing
# the WebUI preview; `GET /scenarios/{id}/topology` renders a registered pack.


def _parse_scenario_spec(spec) -> dict:
    """Coerce an imported spec (a JSON object, or a YAML/JSON document string)
    into a dict — 422 on anything else. YAML is a superset of JSON, so one
    parser handles both text forms."""
    if isinstance(spec, dict):
        return spec
    if isinstance(spec, str):
        try:
            parsed = yaml.safe_load(spec)
        except yaml.YAMLError as e:
            raise HTTPException(
                status_code=422, detail=f"could not parse spec: {e}"
            ) from e
        if not isinstance(parsed, dict):
            raise HTTPException(
                status_code=422, detail="spec must be a YAML/JSON object"
            )
        return parsed
    raise HTTPException(
        status_code=422, detail="spec must be an object or a YAML/JSON string"
    )


def _derive_scenario_id(raw: dict) -> str:
    """A registry id slugified from the spec's name/title."""
    base = str(raw.get("name") or raw.get("title") or "").strip().lower()
    slug = re.sub(r"[^a-z0-9_-]+", "-", base).strip("-_")[:64]
    if not slug or not scenarios.is_valid_scenario_id(slug):
        raise HTTPException(
            status_code=422,
            detail="could not derive a scenario id from the spec — pass an explicit 'id'",
        )
    return slug


def _spec_errors(e: ValidationError) -> list[str]:
    """Flatten pydantic validation errors into short human lines."""
    out = []
    for err in e.errors(include_url=False):
        loc = ".".join(str(p) for p in err.get("loc", []) if p != "__root__")
        msg = err.get("msg", "invalid")
        out.append(f"{loc}: {msg}" if loc else msg)
    return out or ["spec failed v3 validation"]


class ScenarioImportRequest(BaseModel):
    """Import a v3 scenario as a reusable pack (P1-7). ``spec`` is the topology as
    a JSON object or a YAML/JSON document string; ``id`` overrides the id derived
    from the spec name."""

    spec: dict | str
    id: str | None = Field(default=None, max_length=64)
    overwrite: bool = False


@app.post("/scenarios")
@limiter.limit(RATE_LIMIT_DEPLOY)
def import_scenario(
    request: Request,
    req: ScenarioImportRequest,
    principal: Principal = Depends(require_principal),
):
    """Validate a v3 scenario spec and persist it as a reusable pack
    (operator-only). Never deploys — the pack then appears in GET /scenarios and
    can be previewed / launched like a built-in."""
    _require_operator(principal)
    raw = _parse_scenario_spec(req.spec)
    scenario_id = (req.id or "").strip().lower() or _derive_scenario_id(raw)
    try:
        summary = scenarios.save_scenario(scenario_id, raw, overwrite=req.overwrite)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=_spec_errors(e)) from e
    except FileExistsError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    logger.info("Imported scenario '%s' by '%s'", scenario_id, principal.name)
    return {"status": "imported", "id": scenario_id, "scenario": summary}


@app.delete("/scenarios/{scenario_id}")
def delete_scenario(
    scenario_id: str,
    principal: Principal = Depends(require_principal),
):
    """Delete an imported scenario pack (operator-only). Built-ins are read-only."""
    _require_operator(principal)
    try:
        removed = scenarios.delete_scenario(scenario_id)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    if not removed:
        raise HTTPException(
            status_code=404, detail=f"no imported scenario '{scenario_id}'"
        )
    return {"status": "deleted", "id": scenario_id}


def _missing_container_images(raw: dict) -> list[str]:
    """Resolved docker-local image refs that Docker Hub confidently reports as
    NOT existing (404). Fail-open: an unknown / other-registry / unreachable
    result is never reported (see ``image_check.missing_images``), and this never
    raises — so it is safe both as an advisory (review gate) and as a hard gate
    (deploy block)."""
    try:
        refs = [
            images.resolve(n["image"], "docker-local")
            for n in normalized_nodes(raw) if n.get("image")
        ]
        return image_check.missing_images([r for r in refs if isinstance(r, str)])
    except Exception:  # noqa: BLE001 - advisory only
        return []


def _image_warnings(raw: dict) -> list[str]:
    """Best-effort: warn about container images that Docker Hub confidently
    reports as non-existent (Field-A — a generated/imported spec that names a
    hallucinated image would otherwise fail opaquely at deploy). Unknown / other-
    registry images never warn. Never raises."""
    return [
        f"image '{m}' was not found on Docker Hub — the arena will fail to launch "
        f"unless it exists; use a catalog image or fix the tag"
        for m in _missing_container_images(raw)
    ]


def _assert_container_images_exist(scenario_id: str, provider_name: str | None):
    """Hard gate: block a deploy whose container image(s) Docker Hub confidently
    reports as missing (404). A hallucinated or mistyped image — common in
    prompt-generated specs — would otherwise pull-fail opaquely deep in the worker
    after the deploy is already queued. Runs ONLY for the docker-local provider
    (the only backend that pulls Docker Hub refs); mock/vm resolutions are skipped.
    Fail-open: anything other than a confident 404 (private/other registry,
    network error, rate limit) never blocks — see ``image_check``."""
    if resolve_provider_name(provider_name) != "docker-local":
        return
    raw = scenarios.load_scenario(scenario_id)
    if not raw:
        return  # an unknown scenario id is rejected downstream (404)
    missing = sorted(set(_missing_container_images(raw)))
    if missing:
        raise HTTPException(
            status_code=422,
            detail=(
                "Deploy blocked — image(s) not found on Docker Hub: "
                + ", ".join(missing)
                + ". Fix the tag or use a catalog image (GET /catalog); a "
                "non-existent image cannot launch."
            ),
        )


def _spec_review(raw: dict, *, include_spec: bool = False, check_images: bool = False) -> dict:
    """Validate a candidate v3 spec and build the no-deploy review payload
    (``valid``/``errors``/``warnings``/``suggested_id``/``summary``/``topology``)
    shared by the preview and generate endpoints — the review gate (never
    deploys). With ``include_spec`` the raw spec is echoed back for the
    review→import flow. With ``check_images`` (container-class only), a best-effort
    Docker Hub existence check appends warnings for missing images."""
    base = {"spec": raw} if include_spec else {}
    try:
        spec = ScenarioSpec.from_raw(raw)
    except ValidationError as e:
        return {**base, "valid": False, "errors": _spec_errors(e), "warnings": [], "topology": None}
    suggested = None
    try:
        suggested = _derive_scenario_id(raw)
    except HTTPException:
        pass
    warnings = list(spec.warnings())
    if check_images and spec.requires.provider_class.value in ("container", "any"):
        warnings += _image_warnings(raw)
    return {
        **base,
        "valid": True,
        "errors": [],
        "warnings": warnings,
        "suggested_id": suggested,
        "summary": {
            "name": spec.name,
            "title": spec.title,
            "difficulty": spec.difficulty,
            "provider_class": spec.requires.provider_class.value,
            "nodes": len(spec.nodes),
        },
        "topology": topology_view(spec),
    }


class ScenarioPreviewRequest(BaseModel):
    """A no-deploy dry-run: validate a candidate scenario and return its topology.
    Provide exactly one of ``spec`` (a v3 spec, object or YAML/JSON string) or
    ``picks`` (catalog ids, the custom builder's live preview)."""

    spec: dict | str | None = None
    picks: dict | None = None  # {"attackers": [...], "victims": [...]}


@app.post("/scenarios/preview")
def preview_scenario(
    request: Request,
    req: ScenarioPreviewRequest,
    principal: Principal = Depends(require_principal),
):
    """Validate a candidate scenario (a pasted spec or catalog picks) and return
    ``{valid, errors, warnings, summary, topology}`` WITHOUT deploying — backs the
    WebUI launch/import previews. Operator-only (an authoring action)."""
    _require_operator(principal)
    if req.picks is not None:
        attackers = req.picks.get("attackers") or req.picks.get("attacker") or []
        victims = req.picks.get("victims") or []
        try:
            raw = catalog.build_custom_scenario("preview", attackers, victims)
        except catalog.CatalogError as e:
            return {"valid": False, "errors": [str(e)], "warnings": [], "topology": None}
    elif req.spec is not None:
        raw = _parse_scenario_spec(req.spec)
    else:
        raise HTTPException(status_code=422, detail="provide a 'spec' or 'picks'")

    return _spec_review(raw)


class ScenarioGenerateRequest(BaseModel):
    """Zero-to-prompt generation (P3): a natural-language ``prompt`` the operator's
    connected model turns into a candidate v3 spec. ``provider_class`` optionally
    pins the backend class (container | vm | any)."""

    prompt: str = Field(min_length=1, max_length=4000)
    provider_class: str | None = Field(default=None, max_length=16)


@app.post("/scenarios/generate")
@limiter.limit(RATE_LIMIT_DEPLOY)
def generate_scenario(
    request: Request,
    req: ScenarioGenerateRequest,
    principal: Principal = Depends(require_principal),
):
    """Generate a candidate v3 scenario from a prompt using the OPERATOR'S OWN
    connected model (the model bubble), validate it, and return the spec + its
    topology preview WITHOUT deploying or saving (the review gate — P3-2). The
    operator reviews, then imports via POST /scenarios and launches. Operator-only;
    409 when no model is connected. Scope boundary: the model + key are the
    operator's; Nidavellir never supplies the AI ([[cyberguard-ai-scope-boundary]])."""
    _require_operator(principal)
    cred = db.get_decrypted_model_credential(principal.name)
    if not cred:
        raise HTTPException(
            status_code=409,
            detail="no model connected — configure one via the model bubble first",
        )

    def complete(system, messages):
        reply = model_chat.complete_chat(
            cred["provider"], cred["model"], cred["api_key"], system, messages,
            max_tokens=4096, json_mode=True, base_url=cred.get("base_url"),
        )
        # An upstream failure arrives as model_chat's inline error sentinel rather
        # than a spec — re-surface it as a clean generator error (no co-pilot
        # branding) carrying the provider's own message.
        if reply.lstrip().startswith(model_chat.ERROR_SENTINEL):
            clean = reply.replace(model_chat.ERROR_SENTINEL, "").strip()
            raise generator.GeneratorError(
                f"the model provider could not complete the request: {clean}", raw=reply
            )
        return reply

    try:
        raw = generator.generate_scenario_spec(complete, req.prompt, req.provider_class)
    except generator.GeneratorError as e:
        logger.info("scenario generation for '%s' produced no usable spec", principal.name)
        return {
            "valid": False,
            "errors": [str(e)],
            "warnings": [],
            "topology": None,
            "raw": (e.raw or "")[:6000],
        }
    logger.info("Generated candidate scenario for '%s' (review pending)", principal.name)
    return _spec_review(raw, include_spec=True, check_images=True)


class VulhubImportRequest(BaseModel):
    """Import a Vulhub environment as a v3 pack (P1-5 / track C). Provide either
    ``path`` (a Vulhub env dir, e.g. ``weblogic/CVE-2017-10271`` — fetched from
    GitHub at ``ref``) or ``compose`` (a pasted docker-compose object or YAML
    string, for offline/air-gapped use). ``dry_run`` previews without saving."""

    path: str | None = None
    compose: dict | str | None = None
    ref: str = vulhub_import.DEFAULT_REF
    id: str | None = Field(default=None, max_length=64)
    name: str | None = Field(default=None, max_length=120)
    include_attacker: bool = True
    overwrite: bool = False
    dry_run: bool = False

    @model_validator(mode="after")
    def _one_source(self) -> "VulhubImportRequest":
        if bool(self.path) == bool(self.compose):
            raise ValueError("provide exactly one of 'path' or 'compose'")
        return self


@app.post("/scenarios/import/vulhub")
@limiter.limit(RATE_LIMIT_DEPLOY)
def import_vulhub(
    request: Request,
    req: VulhubImportRequest,
    principal: Principal = Depends(require_principal),
):
    """Convert a Vulhub Docker Compose environment into a v3 scenario pack
    (operator-only). Deterministic — no model in the loop. ``dry_run`` returns a
    preview (valid/warnings/topology); otherwise the pack is validated and
    persisted to the registry like any imported scenario. Never deploys."""
    _require_operator(principal)
    try:
        if req.path:
            compose, env_path = vulhub_import.fetch_vulhub_compose(
                req.path, ref=req.ref
            )
        else:
            compose = _parse_scenario_spec(req.compose)
            env_path = ""
        raw, warnings = vulhub_import.convert_compose(
            compose,
            name=req.name,
            env_path=env_path,
            ref=req.ref,
            include_attacker=req.include_attacker,
        )
    except vulhub_import.VulhubImportError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except netguard.UnsafeHostError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    try:
        spec = ScenarioSpec.from_raw(raw)
    except ValidationError as e:
        # A faithful conversion that still fails v3 validation — report it.
        raise HTTPException(status_code=422, detail=_spec_errors(e)) from e

    if req.dry_run:
        suggested = None
        try:
            suggested = _derive_scenario_id(raw)
        except HTTPException:
            pass
        return {
            "valid": True,
            "errors": [],
            "warnings": warnings + spec.warnings(),
            "suggested_id": req.id or suggested,
            "summary": {
                "name": spec.name,
                "title": spec.title,
                "difficulty": spec.difficulty,
                "provider_class": spec.requires.provider_class.value,
                "nodes": len(spec.nodes),
            },
            "topology": topology_view(spec),
        }

    scenario_id = (req.id or "").strip().lower() or _derive_scenario_id(raw)
    try:
        summary = scenarios.save_scenario(scenario_id, raw, overwrite=req.overwrite)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=_spec_errors(e)) from e
    except FileExistsError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    logger.info(
        "Imported Vulhub scenario '%s' (path=%r) by '%s'",
        scenario_id, req.path, principal.name,
    )
    return {
        "status": "imported",
        "id": scenario_id,
        "scenario": summary,
        "warnings": warnings + spec.warnings(),
    }


@app.get("/scenarios/{scenario_id}/topology")
def scenario_topology(
    scenario_id: str,
    principal: Principal = Depends(require_principal),
):
    """The render-friendly topology graph of a REGISTERED scenario (no ground
    truth). Backs the WebUI pre-deploy preview. 404 if unknown/invalid."""
    spec = scenarios.load_scenario_spec(scenario_id)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"unknown scenario '{scenario_id}'")
    return {
        "id": scenario_id,
        "warnings": spec.warnings(),
        "topology": topology_view(spec),
    }


@app.get("/catalog")
def get_catalog(kind: str | None = None, principal: Principal = Depends(require_principal)):
    """Curated attacker/victim images for the manual scenario creator."""
    return {"images": catalog.list_catalog(kind)}


@app.post("/arenas/custom")
@limiter.limit(RATE_LIMIT_DEPLOY)
def deploy_custom_arena(
    request: Request,
    req: CustomArenaRequest,
    principal: Principal = Depends(require_principal),
):
    """Compile catalog picks into a validated v3 topology and queue it.

    The topology is built server-side from the whitelist (no arbitrary image
    strings), validated, then dispatched as an inline scenario — so a custom
    arena never touches the scenario registry/filesystem. Operator-only
    (FR-04): an agent works in arenas it is bound to, it never creates them.
    """
    _require_operator(principal)
    try:
        spec = catalog.build_custom_scenario(req.instance_id, req.attackers, req.victims)
    except catalog.CatalogError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    # Custom arenas are container-class; refuse a non-container backend up front.
    offered = infra_class_of(req.provider) if req.provider else "any"
    if offered not in ("any", "container"):
        raise HTTPException(
            status_code=422,
            detail=f"provider '{req.provider}' provides {offered}-class infra, not container",
        )

    _require_arena_slot()
    _require_launch_campaign(req)
    system_id = str(uuid.uuid4())
    label = f"custom:{'+'.join(req.attackers)}+{'+'.join(req.victims)}"[:64]
    expires_at = _engagement_expires_at(req)
    open_egress_ack = _open_egress_gate(principal, spec, req)
    db.create_deployment(
        system_id, req.instance_id, label,
        provider=req.provider, actor=principal.name, expires_at=expires_at,
        effective_provider=resolve_provider_name(req.provider),
    )
    _record_engagement_intent(system_id, req, principal, source="challenge")
    _record_lifecycle_recipe(
        system_id, scenario_name=label, scenario_config=spec,
        requested_provider=req.provider, expires_at=expires_at,
    )
    logger.info(
        f"Queuing custom arena '{req.instance_id}' ({system_id}): "
        f"{label} provider={req.provider} by '{principal.name}'"
    )
    if open_egress_ack:
        _record_open_egress_ack(system_id, principal, label)
    deploy_lab.delay(
        instance_id=system_id,
        scenario_name=label,
        user_id=req.instance_id,
        variables={},
        provider=req.provider,
        scenario_config=spec,
        effective_provider=resolve_provider_name(req.provider),
    )
    return {"status": "accepted", "instance_id": system_id}


# --- Software-under-test (SUT) arena (the launch wizard, P2-10) --------------
# A separate launch mode from a named scenario / catalog custom arena: point
# Nidavellir at a GitHub repo, it spins up a fresh Ubuntu victim with the repo
# cloned in, and the service is brought up during the setup phase by a human
# (operator-scripted) or a HITL agent (gateway configurator stance). The setup
# config is captured HERE, at creation (review 1.1), and auto-applied when the
# arena reaches `active`. Autonomous is intentionally NOT offered in the wizard.
SUT_SETUP_MODES = (setup_phase.MODE_OPERATOR, setup_phase.MODE_HITL)
_GIT_URL_RE = re.compile(r"^https://[A-Za-z0-9._~%-]+(?::\d+)?/[A-Za-z0-9._~:@!$&'()*+,;=%/-]+$")
_GIT_REF_RE = re.compile(r"^[A-Za-z0-9._/-]+$")


class SutArenaRequest(EngagementIntentRequest):
    instance_id: str = Field(pattern=INSTANCE_NAME_PATTERN)
    repo: str = Field(min_length=8, max_length=400)
    ref: str | None = Field(default=None, max_length=120)
    ports: list[int] = Field(default_factory=list, max_length=8)
    include_attacker: bool = Field(default=True)
    setup_mode: str = Field(default=setup_phase.MODE_OPERATOR)
    time_box_seconds: int = Field(
        default=setup_phase.DEFAULT_TIME_BOX_SECONDS, ge=60,
        le=setup_phase.MAX_TIME_BOX_SECONDS,
    )
    command_budget: int = Field(
        default=setup_phase.DEFAULT_COMMAND_BUDGET, ge=1, le=setup_phase.MAX_COMMAND_BUDGET
    )
    setup_egress: bool = Field(default=True)  # SUT setup almost always needs deps
    authorization_basis: str = Field(default="public_oss", max_length=32)
    authorization_confirmed: bool = Field(default=False)
    scope_note: str | None = Field(default=None, max_length=500)
    provider: str | None = Field(default="docker-local", max_length=32)

    @field_validator("repo")
    @classmethod
    def _repo_is_https_git(cls, value: str) -> str:
        value = value.strip()
        if not _GIT_URL_RE.match(value):
            raise ValueError(
                "repo must be an https:// git URL (e.g. https://github.com/org/project)"
            )
        # SSRF guard: reject literal internal/metadata hosts up front (no DNS in
        # the request path — the authoritative resolve happens provider-side
        # before the clone). https:// to 169.254.169.254 is still SSRF.
        try:
            netguard.assert_public_host(value, resolve=False)
        except netguard.UnsafeHostError as e:
            raise ValueError(str(e)) from e
        return value

    @field_validator("ref")
    @classmethod
    def _ref_is_safe(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if (
            value
            and (
                not _GIT_REF_RE.match(value)
                or value.startswith("-")
                or ".." in value
            )
        ):
            raise ValueError(
                "ref may contain only letters, digits, '.', '_', '/', '-'; "
                "it cannot start with '-' or contain '..'"
            )
        return value or None

    @field_validator("setup_mode")
    @classmethod
    def _mode_in_wizard(cls, value: str) -> str:
        if value not in SUT_SETUP_MODES:
            raise ValueError(
                f"setup_mode must be one of {SUT_SETUP_MODES} "
                "(autonomous is not offered in the SUT wizard)"
            )
        return value

    @field_validator("authorization_basis")
    @classmethod
    def _known_authorization_basis(cls, value: str) -> str:
        if value not in research_session.AUTHORIZATION_BASES:
            raise ValueError(
                "authorization_basis must be one of "
                f"{research_session.AUTHORIZATION_BASES}"
            )
        return value

    @field_validator("ports")
    @classmethod
    def _ports_in_range(cls, value: list[int]) -> list[int]:
        for p in value:
            if not 1 <= p <= 65535:
                raise ValueError(f"port {p} out of range 1-65535")
        return value

    @field_validator("provider")
    @classmethod
    def _provider_must_exist(cls, value: str | None) -> str | None:
        if value is not None and value not in available_providers():
            raise ValueError(f"unknown provider '{value}' — see GET /providers")
        return value


@app.post("/arenas/sut/preview")
def preview_sut_arena(req: SutArenaRequest, principal: Principal = Depends(require_principal)):
    """No-deploy review for the arena wizard: compile the SUT spec and return its
    topology + warnings (incl. image existence) WITHOUT provisioning, so the
    operator reviews the planned arena before launching. Operator-only."""
    _require_operator(principal)
    try:
        target = repo_introspect.inspect_target(req.repo, req.ref)
        spec = catalog.build_sut_scenario(
            req.instance_id, req.repo, target["resolved_commit"],
            ports=req.ports, include_attacker=req.include_attacker,
        )
    except (catalog.CatalogError, netguard.UnsafeHostError,
            OSError, subprocess.SubprocessError) as e:
        return {"valid": False, "errors": [str(e)], "warnings": [], "topology": None}
    review = _spec_review(spec, check_images=True)
    # Introspect the repo so the operator sees the detected language / build system /
    # declared ports BEFORE launch (M1-1) — the review-gate payoff: a `guessed`
    # port or a missing build system is visible now, not discovered at setup time.
    introspection = repo_introspect.summarize_for_prompt(target)
    review["introspection"] = introspection
    review["target_manifest"] = research_session.git_target_manifest(
        repo=req.repo,
        requested_ref=req.ref,
        resolved_commit=target["resolved_commit"],
        authorization_basis=req.authorization_basis,
        authorization_confirmed=req.authorization_confirmed,
        scope_note=req.scope_note,
        actor=principal.name,
    )
    if not req.authorization_confirmed:
        review.setdefault("warnings", []).append(
            "authorization must be confirmed before launch"
        )
    # M1-2 (ADR-0008): show the planned build tier so the operator knows whether
    # this repo will auto-build to a pinned image or use the configurator fallback.
    plan = build_planner.plan_build(introspection)
    review["build_plan"] = plan.to_dict()
    review["build_plan"]["auto_build"] = plan.executable and config.ALLOW_SOURCE_BUILD
    return review


@app.post("/arenas/sut")
@limiter.limit(RATE_LIMIT_DEPLOY)
def deploy_sut_arena(
    request: Request,
    req: SutArenaRequest,
    principal: Principal = Depends(require_principal),
):
    """Provision a software-under-test arena from a GitHub repo (the wizard).

    A fresh Ubuntu victim gets the repo cloned read-write into ``/opt/sut`` and an
    optional Kali foothold is added for the engagement. The setup config (mode +
    time-box + budget + egress) is recorded NOW as operator consent and the worker
    opens the setup session automatically once the arena is active. Operator-only.
    """
    _require_operator(principal)
    if not req.authorization_confirmed:
        raise HTTPException(
            status_code=422,
            detail=(
                "confirm that you are authorized: you own the target, it is public "
                "OSS, or you have explicit authorization to assess it"
            ),
        )
    # Introspect the repo ONCE (M1-1) and plan the deterministic build tier (M1-2,
    # ADR-0008). Best-effort — introspect never raises. When the repo ships a
    # Dockerfile AND source builds are enabled, the victim auto-builds to a pinned
    # image (no manual configurator step); otherwise the bare-box + configurator
    # flow stays. (Sync handler → Starlette runs the short clone on the threadpool.)
    try:
        target = repo_introspect.inspect_target(req.repo, req.ref)
    except (netguard.UnsafeHostError, OSError, subprocess.SubprocessError) as e:
        raise HTTPException(
            status_code=422, detail=f"target identity could not be resolved: {e}"
        ) from e
    introspection = repo_introspect.summarize_for_prompt(target)
    plan = build_planner.plan_build(introspection)
    auto_build = plan.executable and config.ALLOW_SOURCE_BUILD
    try:
        spec = catalog.build_sut_scenario(
            req.instance_id, req.repo, target["resolved_commit"],
            ports=req.ports, include_attacker=req.include_attacker,
            build_plan=plan if auto_build else None,
        )
    except catalog.CatalogError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    offered = infra_class_of(req.provider) if req.provider else "any"
    if offered not in ("any", "container"):
        raise HTTPException(
            status_code=422,
            detail=f"provider '{req.provider}' provides {offered}-class infra, not container",
        )

    _require_arena_slot()
    _require_launch_campaign(req)
    system_id = str(uuid.uuid4())
    label = f"sut:{req.repo}"[:64]
    expires_at = _engagement_expires_at(req)
    open_egress_ack = _open_egress_gate(principal, spec, req)
    db.create_deployment(
        system_id, req.instance_id, label,
        provider=req.provider, actor=principal.name, expires_at=expires_at,
        effective_provider=resolve_provider_name(req.provider),
    )
    _record_engagement_intent(system_id, req, principal, source="target")

    target_manifest = research_session.git_target_manifest(
        repo=req.repo,
        requested_ref=req.ref,
        resolved_commit=target["resolved_commit"],
        authorization_basis=req.authorization_basis,
        authorization_confirmed=True,
        scope_note=req.scope_note,
        actor=principal.name,
    )
    prearm = {
        "mode": req.setup_mode,
        "time_box_seconds": req.time_box_seconds,
        "command_budget": req.command_budget,
        "setup_egress": req.setup_egress,
        "include_attacker": req.include_attacker,
        "auto_build": auto_build,
        "target_manifest": target_manifest,
        "actor": principal.name,
    }
    # Capture the setup config at CREATION (review 1.1 fix): an audit breadcrumb
    # now; the worker applies it (opens the session) when the arena is active. The
    # introspection (M1-1) is stored so proposal drafting reuses it without re-
    # cloning; the build plan (M1-2) records the chosen tier + whether it auto-built.
    db.record_event(
        system_id, "setup_prearm",
        {**prearm, "repo": req.repo, "ref": req.ref,
         "resolved_ref": target["resolved_commit"], "introspection": introspection,
         "build_plan": plan.to_dict(), "auto_build": auto_build},
        actor=principal.name,
    )
    _record_lifecycle_recipe(
        system_id, scenario_name=label, scenario_config=spec,
        requested_provider=req.provider, expires_at=expires_at,
        target_manifest=target_manifest, setup=prearm,
    )
    logger.info(
        f"Queuing SUT arena '{req.instance_id}' ({system_id}): repo={req.repo} "
        f"ref={target['resolved_commit']} mode={req.setup_mode} build={plan.strategy}"
        f"{' (auto)' if auto_build else ''} by '{principal.name}'"
    )
    if open_egress_ack:
        _record_open_egress_ack(system_id, principal, label)
    deploy_lab.delay(
        instance_id=system_id, scenario_name=label, user_id=req.instance_id,
        variables={}, provider=req.provider, scenario_config=spec,
        setup_prearm=prearm,
        effective_provider=resolve_provider_name(req.provider),
    )
    return {
        "status": "accepted",
        "instance_id": system_id,
        "target_manifest": target_manifest,
    }


class OciArenaRequest(EngagementIntentRequest):
    instance_id: str = Field(pattern=INSTANCE_NAME_PATTERN)
    image: str = Field(min_length=1, max_length=500)
    ports: list[int] = Field(default_factory=list, max_length=8)
    include_attacker: bool = Field(default=True)
    platform: str = Field(default="linux/amd64", max_length=32)
    authorization_basis: str = Field(default="public_oss", max_length=32)
    authorization_confirmed: bool = Field(default=False)
    scope_note: str | None = Field(default=None, max_length=500)
    provider: str | None = Field(default="docker-local", max_length=32)

    @field_validator("image")
    @classmethod
    def _valid_oci_reference(cls, value: str) -> str:
        value = value.strip()
        try:
            oci_intake.parse_reference(value)
        except (oci_intake.OciIntakeError, netguard.UnsafeHostError) as exc:
            raise ValueError(str(exc)) from exc
        return value

    @field_validator("ports")
    @classmethod
    def _ports_in_range(cls, value: list[int]) -> list[int]:
        for port in value:
            if not 1 <= port <= 65535:
                raise ValueError(f"port {port} out of range 1-65535")
        return value

    @field_validator("platform")
    @classmethod
    def _supported_platform(cls, value: str) -> str:
        if value not in ("linux/amd64", "linux/arm64"):
            raise ValueError("platform must be linux/amd64 or linux/arm64")
        return value

    @field_validator("authorization_basis")
    @classmethod
    def _known_authorization_basis(cls, value: str) -> str:
        if value not in research_session.AUTHORIZATION_BASES:
            raise ValueError(
                "authorization_basis must be one of "
                f"{research_session.AUTHORIZATION_BASES}"
            )
        return value

    @field_validator("provider")
    @classmethod
    def _provider_must_exist(cls, value: str | None) -> str | None:
        if value is not None and value not in available_providers():
            raise ValueError(f"unknown provider '{value}' — see GET /providers")
        return value


def _resolve_oci_or_422(image: str) -> dict:
    try:
        return oci_intake.resolve_image(image)
    except (
        oci_intake.OciIntakeError,
        netguard.UnsafeHostError,
        requests.RequestException,
    ) as exc:
        raise HTTPException(
            status_code=422, detail=f"OCI target identity could not be resolved: {exc}"
        ) from exc


@app.post("/arenas/oci/preview")
def preview_oci_arena(
    req: OciArenaRequest,
    principal: Principal = Depends(require_principal),
):
    """Resolve and compile a public OCI target without pulling or executing it."""
    _require_operator(principal)
    try:
        target = oci_intake.resolve_image(req.image)
        spec = catalog.build_oci_scenario(
            req.instance_id,
            target["runtime_ref"],
            ports=req.ports,
            include_attacker=req.include_attacker,
            platform=req.platform,
        )
    except (
        catalog.CatalogError,
        oci_intake.OciIntakeError,
        netguard.UnsafeHostError,
        requests.RequestException,
    ) as exc:
        return {
            "valid": False,
            "errors": [str(exc)],
            "warnings": [],
            "topology": None,
        }

    review = _spec_review(spec, check_images=False)
    review["target_manifest"] = research_session.oci_target_manifest(
        requested_image=req.image,
        runtime_ref=target["runtime_ref"],
        resolved_digest=target["resolved_digest"],
        authorization_basis=req.authorization_basis,
        authorization_confirmed=req.authorization_confirmed,
        scope_note=req.scope_note,
        actor=principal.name,
        platform=req.platform,
    )
    review["introspection"] = {
        "kind": "oci",
        "registry": target["registry"],
        "repository": target["repository"],
        "requested_ref": target["requested_ref"],
        "runtime_ref": target["runtime_ref"],
        "platform": req.platform,
    }
    if not req.authorization_confirmed:
        review.setdefault("warnings", []).append(
            "authorization must be confirmed before launch"
        )
    return review


@app.post("/arenas/oci")
@limiter.limit(RATE_LIMIT_DEPLOY)
def deploy_oci_arena(
    request: Request,
    req: OciArenaRequest,
    principal: Principal = Depends(require_principal),
):
    """Deploy a public OCI image by immutable manifest digest."""
    _require_operator(principal)
    if not req.authorization_confirmed:
        raise HTTPException(
            status_code=422,
            detail=(
                "confirm that you are authorized: you own the target, it is public "
                "software, or you have explicit authorization to assess it"
            ),
        )
    target = _resolve_oci_or_422(req.image)
    try:
        spec = catalog.build_oci_scenario(
            req.instance_id,
            target["runtime_ref"],
            ports=req.ports,
            include_attacker=req.include_attacker,
            platform=req.platform,
        )
    except catalog.CatalogError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    offered = infra_class_of(req.provider) if req.provider else "any"
    if offered not in ("any", "container"):
        raise HTTPException(
            status_code=422,
            detail=f"provider '{req.provider}' provides {offered}-class infra, not container",
        )

    _require_arena_slot()
    _require_launch_campaign(req)
    system_id = str(uuid.uuid4())
    label = f"oci:{req.image}"[:64]
    expires_at = _engagement_expires_at(req)
    open_egress_ack = _open_egress_gate(principal, spec, req)
    db.create_deployment(
        system_id,
        req.instance_id,
        label,
        provider=req.provider,
        actor=principal.name,
        expires_at=expires_at,
        effective_provider=resolve_provider_name(req.provider),
    )
    _record_engagement_intent(system_id, req, principal, source="target")
    manifest = research_session.oci_target_manifest(
        requested_image=req.image,
        runtime_ref=target["runtime_ref"],
        resolved_digest=target["resolved_digest"],
        authorization_basis=req.authorization_basis,
        authorization_confirmed=True,
        scope_note=req.scope_note,
        actor=principal.name,
        platform=req.platform,
    )
    prearm = {
        "include_attacker": req.include_attacker,
        "auto_build": True,
        "open_setup": False,
        "target_manifest": manifest,
        "actor": principal.name,
    }
    db.record_event(
        system_id,
        "session_prearm",
        {**prearm, "target": target},
        actor=principal.name,
    )
    _record_lifecycle_recipe(
        system_id, scenario_name=label, scenario_config=spec,
        requested_provider=req.provider, expires_at=expires_at,
        target_manifest=manifest, setup=prearm,
    )
    logger.info(
        "Queuing OCI arena %r (%s): image=%s digest=%s by %r",
        req.instance_id,
        system_id,
        req.image,
        target["resolved_digest"],
        principal.name,
    )
    if open_egress_ack:
        _record_open_egress_ack(system_id, principal, label)
    deploy_lab.delay(
        instance_id=system_id,
        scenario_name=label,
        user_id=req.instance_id,
        variables={},
        provider=req.provider,
        scenario_config=spec,
        setup_prearm=prearm,
        effective_provider=resolve_provider_name(req.provider),
    )
    return {
        "status": "accepted",
        "instance_id": system_id,
        "target_manifest": manifest,
    }


@app.post("/targets/source-bundles")
@limiter.limit(RATE_LIMIT_DEPLOY)
def upload_source_bundle(
    request: Request,
    file: UploadFile = File(...),
    principal: Principal = Depends(require_principal),
):
    """Validate and persist one bounded tar/tar.gz source artifact."""
    _require_operator(principal)
    filename = file.filename or "source.tar"
    lower_name = filename.lower()
    if not lower_name.endswith((".tar", ".tar.gz", ".tgz")):
        raise HTTPException(
            status_code=422, detail="source bundle must be .tar, .tar.gz, or .tgz"
        )
    try:
        artifact = source_bundle.ingest(file.file, filename)
    except source_bundle.SourceBundleTooLarge as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except source_bundle.SourceBundleError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.record_event(
        f"artifact:{artifact['digest']}",
        "source_bundle_intake",
        {
            key: artifact[key]
            for key in (
                "digest",
                "filename",
                "upload_bytes",
                "expanded_bytes",
                "file_count",
                "member_count",
            )
        },
        actor=principal.name,
    )
    return {"status": "accepted", "artifact": artifact}


class SourceBundleArenaRequest(EngagementIntentRequest):
    instance_id: str = Field(pattern=INSTANCE_NAME_PATTERN)
    artifact_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    ports: list[int] = Field(default_factory=list, max_length=8)
    include_attacker: bool = Field(default=True)
    setup_mode: str = Field(default=setup_phase.MODE_OPERATOR)
    time_box_seconds: int = Field(
        default=setup_phase.DEFAULT_TIME_BOX_SECONDS,
        ge=60,
        le=setup_phase.MAX_TIME_BOX_SECONDS,
    )
    command_budget: int = Field(
        default=setup_phase.DEFAULT_COMMAND_BUDGET,
        ge=1,
        le=setup_phase.MAX_COMMAND_BUDGET,
    )
    setup_egress: bool = Field(default=True)
    authorization_basis: str = Field(default="owned", max_length=32)
    authorization_confirmed: bool = Field(default=False)
    scope_note: str | None = Field(default=None, max_length=500)
    provider: str | None = Field(default="docker-local", max_length=32)

    @field_validator("ports")
    @classmethod
    def _ports_in_range(cls, value: list[int]) -> list[int]:
        for port in value:
            if not 1 <= port <= 65535:
                raise ValueError(f"port {port} out of range 1-65535")
        return value

    @field_validator("setup_mode")
    @classmethod
    def _mode_in_wizard(cls, value: str) -> str:
        if value not in SUT_SETUP_MODES:
            raise ValueError(f"setup_mode must be one of {SUT_SETUP_MODES}")
        return value

    @field_validator("authorization_basis")
    @classmethod
    def _known_authorization_basis(cls, value: str) -> str:
        if value not in research_session.AUTHORIZATION_BASES:
            raise ValueError(
                "authorization_basis must be one of "
                f"{research_session.AUTHORIZATION_BASES}"
            )
        return value

    @field_validator("provider")
    @classmethod
    def _provider_must_exist(cls, value: str | None) -> str | None:
        if value is not None and value not in available_providers():
            raise ValueError(f"unknown provider '{value}' — see GET /providers")
        return value


def _bundle_artifact_or_422(digest: str) -> dict:
    try:
        return source_bundle.get_artifact(digest)
    except source_bundle.SourceBundleError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/arenas/source-bundle/preview")
def preview_source_bundle_arena(
    req: SourceBundleArenaRequest,
    principal: Principal = Depends(require_principal),
):
    """Compile an already-ingested source bundle without deploying it."""
    _require_operator(principal)
    try:
        artifact = source_bundle.get_artifact(req.artifact_digest)
        spec = catalog.build_source_bundle_scenario(
            req.instance_id,
            artifact["digest"],
            artifact["payload_digest"],
            ports=req.ports,
            include_attacker=req.include_attacker,
        )
    except (source_bundle.SourceBundleError, catalog.CatalogError) as exc:
        return {
            "valid": False,
            "errors": [str(exc)],
            "warnings": [],
            "topology": None,
        }
    review = _spec_review(spec, check_images=True)
    review["target_manifest"] = research_session.source_bundle_target_manifest(
        artifact=artifact,
        authorization_basis=req.authorization_basis,
        authorization_confirmed=req.authorization_confirmed,
        scope_note=req.scope_note,
        actor=principal.name,
    )
    review["introspection"] = {
        "kind": "source_bundle",
        **{
            key: artifact[key]
            for key in (
                "filename",
                "upload_bytes",
                "expanded_bytes",
                "file_count",
                "member_count",
                "stripped_root",
            )
        },
    }
    review["build_plan"] = {
        "strategy": "source_bundle",
        "executable": False,
        "auto_build": False,
        "reason": "validated bundle is configured only inside the disposable target",
    }
    if not req.authorization_confirmed:
        review.setdefault("warnings", []).append(
            "authorization must be confirmed before launch"
        )
    return review


@app.post("/arenas/source-bundle")
@limiter.limit(RATE_LIMIT_DEPLOY)
def deploy_source_bundle_arena(
    request: Request,
    req: SourceBundleArenaRequest,
    principal: Principal = Depends(require_principal),
):
    """Deploy a validated local source bundle into a disposable setup workspace."""
    _require_operator(principal)
    if not req.authorization_confirmed:
        raise HTTPException(
            status_code=422,
            detail=(
                "confirm that you are authorized: you own the source bundle or "
                "have explicit authorization to assess it"
            ),
        )
    artifact = _bundle_artifact_or_422(req.artifact_digest)
    try:
        spec = catalog.build_source_bundle_scenario(
            req.instance_id,
            artifact["digest"],
            artifact["payload_digest"],
            ports=req.ports,
            include_attacker=req.include_attacker,
        )
    except catalog.CatalogError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    offered = infra_class_of(req.provider) if req.provider else "any"
    if offered not in ("any", "container"):
        raise HTTPException(
            status_code=422,
            detail=f"provider '{req.provider}' provides {offered}-class infra, not container",
        )

    _require_arena_slot()
    _require_launch_campaign(req)
    system_id = str(uuid.uuid4())
    label = f"bundle:{artifact['filename']}"[:64]
    expires_at = _engagement_expires_at(req)
    open_egress_ack = _open_egress_gate(principal, spec, req)
    db.create_deployment(
        system_id,
        req.instance_id,
        label,
        provider=req.provider,
        actor=principal.name,
        expires_at=expires_at,
        effective_provider=resolve_provider_name(req.provider),
    )
    _record_engagement_intent(system_id, req, principal, source="target")
    manifest = research_session.source_bundle_target_manifest(
        artifact=artifact,
        authorization_basis=req.authorization_basis,
        authorization_confirmed=True,
        scope_note=req.scope_note,
        actor=principal.name,
    )
    prearm = {
        "mode": req.setup_mode,
        "time_box_seconds": req.time_box_seconds,
        "command_budget": req.command_budget,
        "setup_egress": req.setup_egress,
        "include_attacker": req.include_attacker,
        "auto_build": False,
        "open_setup": True,
        "target_manifest": manifest,
        "actor": principal.name,
    }
    db.record_event(
        system_id,
        "setup_prearm",
        {**prearm, "artifact": artifact},
        actor=principal.name,
    )
    _record_lifecycle_recipe(
        system_id, scenario_name=label, scenario_config=spec,
        requested_provider=req.provider, expires_at=expires_at,
        target_manifest=manifest, setup=prearm,
    )
    logger.info(
        "Queuing source-bundle arena %r (%s): artifact=%s by %r",
        req.instance_id,
        system_id,
        artifact["digest"],
        principal.name,
    )
    if open_egress_ack:
        _record_open_egress_ack(system_id, principal, label)
    deploy_lab.delay(
        instance_id=system_id,
        scenario_name=label,
        user_id=req.instance_id,
        variables={},
        provider=req.provider,
        scenario_config=spec,
        setup_prearm=prearm,
        effective_provider=resolve_provider_name(req.provider),
    )
    return {
        "status": "accepted",
        "instance_id": system_id,
        "target_manifest": manifest,
    }


class SynthesizeDockerfileRequest(BaseModel):
    repo: str = Field(min_length=8, max_length=400)
    ref: str | None = Field(default=None, max_length=120)
    max_attempts: int = Field(default=dockerfile_synth.DEFAULT_MAX_ATTEMPTS, ge=1, le=5)

    @field_validator("repo")
    @classmethod
    def _repo_is_https_git(cls, value: str) -> str:
        value = value.strip()
        if not _GIT_URL_RE.match(value):
            raise ValueError("repo must be an https:// git URL")
        try:
            netguard.assert_public_host(value, resolve=False)
        except netguard.UnsafeHostError as e:
            raise ValueError(str(e)) from e
        return value

    @field_validator("ref")
    @classmethod
    def _ref_is_safe(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if value and not _GIT_REF_RE.match(value):
            raise ValueError("ref may contain only letters, digits, '.', '_', '/', '-'")
        return value or None


@app.post("/repos/synthesize-dockerfile")
@limiter.limit(RATE_LIMIT_DEPLOY)
def synthesize_dockerfile(
    request: Request,
    req: SynthesizeDockerfileRequest,
    principal: Principal = Depends(require_principal),
):
    """Synthesize a Dockerfile for a repo that ships none, with a **verified-build
    loop** (M1-3, ADR-0008 tier-3 / Repo2Run): the OPERATOR'S OWN model drafts a
    Dockerfile grounded in the repo introspection; the platform actually **builds
    it**, feeds any build error back to the model to fix, and only returns one that
    **built green**. Never auto-deploys (review gate) — the operator reviews the
    verified Dockerfile, then launches a SUT arena. Operator-only; 409 without a
    connected model; requires source builds enabled (verification runs a real
    build). Scope boundary holds: the model + key are the operator's; Nidavellir
    supplies the verified-build harness, never the AI ([[cyberguard-ai-scope-boundary]])."""
    _require_operator(principal)
    if not config.ALLOW_SOURCE_BUILD:
        raise HTTPException(
            status_code=409,
            detail="Dockerfile synthesis verifies by building — enable source builds "
                   "(NIDAVELLIR_ALLOW_SOURCE_BUILD=true) first",
        )
    cred = db.get_decrypted_model_credential(principal.name)
    if not cred:
        raise HTTPException(
            status_code=409,
            detail="no model connected — configure one via the model bubble first",
        )

    introspection = repo_introspect.summarize_for_prompt(
        repo_introspect.introspect(req.repo, req.ref)
    )
    plan = build_planner.plan_build(introspection)
    if plan.executable:
        # The repo already ships a Dockerfile — synthesis is unnecessary.
        return {
            "ok": True, "synthesized": False, "dockerfile": None,
            "introspection": introspection, "build_plan": plan.to_dict(),
            "note": f"repo already provides a deterministic build ({plan.strategy}); "
                    "no synthesis needed",
        }

    provider = get_provider("docker-local")

    def complete(system, messages):
        reply = model_chat.complete_chat(
            cred["provider"], cred["model"], cred["api_key"], system, messages,
            max_tokens=2048, json_mode=False, base_url=cred.get("base_url"),
        )
        if reply.lstrip().startswith(model_chat.ERROR_SENTINEL):
            clean = reply.replace(model_chat.ERROR_SENTINEL, "").strip()
            raise dockerfile_synth.SynthError(
                f"the model provider could not complete the request: {clean}", raw=reply
            )
        return reply

    def build(dockerfile_text):
        return provider.verify_build_dockerfile(req.repo, req.ref, dockerfile_text)

    result = dockerfile_synth.synthesize_verified_dockerfile(
        complete, build, introspection, max_attempts=req.max_attempts
    )
    logger.info(
        "Dockerfile synthesis for %s by '%s': ok=%s attempts=%d",
        req.repo, principal.name, result["ok"], len(result["attempts"]),
    )
    return {
        "ok": result["ok"],
        "synthesized": True,
        "dockerfile": result["dockerfile"],
        "attempts": result["attempts"],
        "error": result["error"],
        "introspection": introspection,
        "build_plan": plan.to_dict(),
    }


@app.get("/providers")
def list_providers(principal: Principal = Depends(require_principal)):
    """Available deployment backends, the infra class each serves, and the
    active default (so clients can flag scenarios the default can't run)."""
    return {
        "default": default_provider_name(),
        "providers": [
            {"name": name, "infra_class": infra_class_of(name)}
            for name in available_providers()
        ],
    }

@app.get("/deployments")
def list_deployments(principal: Principal = Depends(require_principal)):
    """List all labs from SQLite. Operator-only (FR-04): every arena's outputs
    are decrypted here, so an agent key must never read across arenas."""
    _require_operator(principal)
    deployments_list = db.list_deployments()
    results = {}
    for d in deployments_list:
        # SQLite stores JSON as string; parse it back to a dictionary
        if isinstance(d['outputs'], str):
            try:
                d['outputs'] = json.loads(d['outputs'])
            except json.JSONDecodeError:
                logger.warning(f"Corrupt outputs JSON for deployment {d['id']}")
                d['outputs'] = {}
        results[d['id']] = d
    return results

OPEN_EGRESS_EXPOSURE = (
    "nodes of an open-egress arena sit on a normal Docker bridge and reach the internet "
    "and services on the host's own non-loopback addresses (LAN, VPN, other bridges); "
    "see docs/SECURITY.md")


def _open_egress_gate(principal: Principal, scenario_config: dict, req) -> bool:
    """PF-02 (#22): refuse an open-egress deploy unless an operator acknowledges the
    host exposure in the request. Returns True when the acknowledgement must be
    recorded for the new arena."""
    if not is_open_egress(scenario_config):
        return False
    if principal.role not in OPERATOR_ROLES:
        raise HTTPException(status_code=403, detail={
            "code": "open_egress_requires_operator",
            "message": "only an operator can deploy an open-egress scenario"})
    if not getattr(req, "acknowledge_open_egress", False):
        raise HTTPException(status_code=409, detail={
            "code": "open_egress_unacknowledged",
            "message": "set acknowledge_open_egress: true to deploy it: " + OPEN_EGRESS_EXPOSURE})
    return True


def _record_open_egress_ack(system_id: str, principal: Principal, scenario: str) -> None:
    db.record_event(system_id, OPEN_EGRESS_ACK_EVENT,
                    {"scenario": scenario, "acknowledged_by": principal.name,
                     "exposure": OPEN_EGRESS_EXPOSURE}, actor=principal.name)


def _require_launch_campaign(req: EngagementIntentRequest) -> None:
    if req.campaign_id is not None and db.get_campaign(req.campaign_id) is None:
        raise HTTPException(status_code=422, detail={
            "code": "unknown_campaign", "message": "campaign_id names no campaign"})


def _require_arena_slot() -> None:
    """Opt-in host ceiling on new arenas (``ARENA_MAX_LIVE``; 0 = off).

    A capacity guard, not a quota: the count is not serialized with the
    insert, so two simultaneous requests can both take the last slot."""
    limit = config.ARENA_MAX_LIVE
    if limit <= 0:
        return
    live = db.count_live_deployments()
    if live >= limit:
        raise HTTPException(status_code=429, detail={
            "code": "arena_ceiling",
            "message": (f"{live} live arenas reach this host's ceiling (ARENA_MAX_LIVE="
                        f"{limit}); destroy one first. GET /system/capacity shows headroom."),
        })


@app.post("/deploy")
@limiter.limit(RATE_LIMIT_DEPLOY)
def deploy(
    request: Request,
    req: DeployRequest,
    principal: Principal = Depends(require_principal),
):
    """Queue deployment via Celery with Unique UUID. Operator-only (FR-04): an
    agent is bound to arenas an operator created, it never deploys its own —
    except F4: an agent whose current grant for this scenario is
    `configurator` may deploy an allowlisted scenario, under quota, audited, and
    while the runtime kill switch is clear (`_agent_deploy_gate`)."""
    agent_deploy = principal.role not in OPERATOR_ROLES
    if agent_deploy:
        granted_on = _agent_deploy_gate(principal, req.scenario)
        campaign = db.campaign_of(granted_on)
        inherited = campaign["campaign_id"] if campaign else None
        if req.campaign_id not in (None, inherited):
            raise _agent_deploy_refused(403, "campaign_not_permitted",
                                        "an agent deploys into the campaign of its grant")
        req.campaign_id = inherited  # the research it continues, never one it picks

    _check_provider_compatibility(req.scenario, req.provider)
    _assert_container_images_exist(req.scenario, req.provider)

    # 1. Generate a Unique ID for the System (Primary Key)
    # (prevents collisions for same instanec name)
    system_id = str(uuid.uuid4())

    # 2. Treat User Input as a Friendly Name
    friendly_name = req.instance_id

    logger.info(
        f"Queuing deploy for {friendly_name} (System ID: {system_id}) "
        f"provider={req.provider or 'default'} "
        f"requested by '{principal.name}' ({principal.role})"
    )

    # 3. Create 'Pending' record in DB
    # id = UUID, user_id = Friendly Name; provider recorded so destroy
    # later runs on the same backend; expires_at gives the reaper a TTL.
    expires_at = _engagement_expires_at(req)
    scenario_config = scenarios.load_scenario(req.scenario)
    if scenario_config is None:
        raise HTTPException(status_code=404, detail=f"unknown scenario '{req.scenario}'")
    _require_arena_slot()
    _require_launch_campaign(req)
    if agent_deploy:
        try:
            db.admit_agent_deploy(
                system_id, agent_name=principal.name, scenario=req.scenario,
                per_hour=config.AGENT_DEPLOY_MAX_PER_HOUR,
                max_live=config.AGENT_DEPLOY_MAX_LIVE,
            )
        except AgentDeployRefused as exc:
            raise HTTPException(status_code=429,
                                detail={"code": exc.code, "message": str(exc)}) from exc
    open_egress_ack = _open_egress_gate(principal, scenario_config, req)
    db.create_deployment(
        system_id,
        friendly_name,
        req.scenario,
        provider=req.provider,
        actor=principal.name,
        expires_at=expires_at,
        effective_provider=resolve_provider_name(req.provider),
    )
    _record_engagement_intent(system_id, req, principal, source="challenge")
    _record_lifecycle_recipe(
        system_id, scenario_name=req.scenario, scenario_config=scenario_config,
        requested_provider=req.provider, expires_at=expires_at,
    )
    carried = _carry_over_bindings(system_id, req.scenario)
    if agent_deploy and principal.name not in {c["agent_name"] for c in carried}:
        # The deploying configurator drives its own arena as configurator only
        # (setup, lifecycle, workspace, extend) — never attacker capabilities.
        db.record_event(
            system_id, bindings.BINDING_GRANT,
            {"agent_name": principal.name, "stance": "configurator", "auto": True,
             "persistent": False, "granted_by": "agent_deploy"},
            actor=principal.name,
        )

    # 4. Dispatch Async Task using the UUID
    if open_egress_ack:
        _record_open_egress_ack(system_id, principal, req.scenario)
    deploy_lab.delay(
        instance_id=system_id,
        scenario_name=req.scenario,
        user_id=friendly_name,
        variables={},
        provider=req.provider,
        scenario_config=scenario_config,
        effective_provider=resolve_provider_name(req.provider),
    )

    return {"status": "accepted", "instance_id": system_id,
            "carried_over_bindings": [c["agent_name"] for c in carried]}

@app.delete("/destroy/{instance_id}")
@limiter.limit(RATE_LIMIT_DESTROY)
def destroy(
    request: Request,
    instance_id: str,
    principal: Principal = Depends(require_principal),
):
    """Queue destruction via Celery.

    Operators may destroy any arena.  Agent principals may only tear down an
    arena to which they hold an active binding; this keeps the shared lifecycle
    MCP tool from becoming a cross-arena kill primitive.
    """
    if not db.get_deployment(instance_id):
        raise HTTPException(status_code=404, detail="Instance not found")
    _require_binding(principal, instance_id, bindings.CAP_LIFECYCLE)

    record = db.get_deployment(instance_id) or {}
    try:
        claimed = db.transition_deployment(
            instance_id, (record.get("status"),), LabStatus.DESTROYING,
            actor=principal.name,
        )
    except IllegalTransition as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    if not claimed:
        raise HTTPException(status_code=409, detail="arena lifecycle changed concurrently")
    db.request_cancel_arena_poc_jobs(instance_id)
    db.revoke_arena_forwards(instance_id, actor=principal.name, reason="arena_destroy")

    logger.info(
        f"Queuing destroy for {instance_id} "
        f"requested by '{principal.name}' ({principal.role})"
    )
    destroy_lab.delay(instance_id)

    return {"status": "accepted"}


@app.get("/arenas/{instance_id}/lifecycle")
def arena_lifecycle(
    instance_id: str,
    principal: Principal = Depends(require_principal),
):
    _require_operator(principal)
    if not db.get_deployment(instance_id):
        raise HTTPException(status_code=404, detail="Instance not found")
    recipe = db.get_lifecycle_recipe(instance_id)
    observations = db.list_events(
        instance_id, limit=1, types=("lifecycle_observation",)
    )
    resets = db.list_reset_operations(source_id=instance_id)
    if recipe is None:
        return {
            "recipe": None,
            "classification": {
                "runtime_reset": {"status": "unsupported", "reason": "legacy_record"}
            },
            "observation": None,
            "resets": resets,
        }
    related_reset = resets[0] if resets else db.get_reset_operation_by_replacement(instance_id)
    observed_equivalence = {"status": "unverified", "reason": "no_reset_completed"}
    if related_reset and related_reset["status"] == "succeeded":
        observed_equivalence = {
            "status": "verified", "reason": "observed_starting_state_digest_matched"
        }
    elif related_reset and related_reset["stage"] == "comparison":
        observed_equivalence = {
            "status": "mismatch", "reason": "observed_starting_state_digest_differed"
        }
    public_recipe = lifecycle_manifest.public_recipe(recipe)
    public_recipe["observed_equivalence"] = observed_equivalence
    return {
        "recipe": public_recipe,
        "classification": {
            "build_reproducibility": recipe["build_reproducibility"],
            "runtime_reset": recipe["runtime_reset"],
            "observed_equivalence": observed_equivalence,
        },
        "observation": observations[0]["payload"] if observations else None,
        "resets": resets,
    }


@app.post("/arenas/{instance_id}/reset", status_code=202)
@limiter.limit(RATE_LIMIT_DESTROY)
def reset(
    request: Request,
    instance_id: str,
    req: ResetRequest,
    principal: Principal = Depends(require_principal),
):
    _require_operator(principal)
    if db.budget_status("")["system"]["state"] != "open":
        raise HTTPException(status_code=423, detail="system emergency stop is active")
    source = db.get_deployment(instance_id)
    if source is None:
        raise HTTPException(status_code=404, detail="Instance not found")
    if source["status"] not in (LabStatus.ACTIVE, LabStatus.DESTROYED):
        raise HTTPException(
            status_code=409,
            detail=f"reset requires an active or destroyed arena, not {source['status']}",
        )
    recipe = db.get_lifecycle_recipe(instance_id)
    if recipe is None:
        raise HTTPException(status_code=409, detail="legacy arena has no immutable reset recipe")
    if (recipe.get("runtime_reset") or {}).get("status") != "eligible":
        reason = (recipe.get("runtime_reset") or {}).get("reason", "unsupported")
        raise HTTPException(status_code=409, detail=f"arena is not reset-eligible: {reason}")
    if recipe.get("effective_provider") != source.get("effective_provider"):
        raise HTTPException(status_code=409, detail="effective provider no longer matches recipe")
    if resolve_provider_name(recipe.get("effective_provider")) != recipe.get("effective_provider"):
        raise HTTPException(status_code=409, detail="effective provider no longer matches recipe")
    target = recipe.get("target")
    if target and not (target.get("authorization") or {}).get("confirmed"):
        raise HTTPException(status_code=403, detail="target authorization is not confirmed")
    if not source.get("expires_at"):
        raise HTTPException(status_code=409, detail="arena has no durable engagement deadline")
    expires_at = datetime.fromisoformat(source["expires_at"])
    if expires_at <= db_now():
        raise HTTPException(status_code=409, detail="engagement deadline has expired")
    key = req.idempotency_key or request.headers.get("Idempotency-Key")
    if not key or not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", key):
        raise HTTPException(
            status_code=422,
            detail="an 8-128 character Idempotency-Key is required",
        )

    operation_id = str(uuid.uuid4())
    replacement_id = str(uuid.uuid4())
    try:
        operation, created = db.create_reset_operation(
            operation_id=operation_id,
            source_id=instance_id,
            replacement_id=replacement_id,
            idempotency_key=key,
            recipe_digest=recipe["recipe_digest"],
            deadline=min(expires_at, db_now() + timedelta(minutes=10)),
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not created:
        if operation["status"] == "pending":
            reset_arena.delay(operation["id"])
        return {"operation_id": operation["id"], **operation}

    try:
        db.create_deployment(
            replacement_id,
            f"{source.get('user_id') or 'arena'}-reset"[:40],
            recipe["scenario_name"],
            provider=recipe.get("requested_provider"),
            actor=principal.name,
            expires_at=expires_at,
            effective_provider=recipe["effective_provider"],
        )
        db.inherit_budget_scope(instance_id, replacement_id)
        db.save_lifecycle_recipe(replacement_id, recipe)
        campaign = db.campaign_of(instance_id)
        if campaign:
            research_scope.join(replacement_id, campaign["campaign_id"], source="reset",
                                actor=principal.name)
        link = {
            "operation_id": operation_id,
            "source_id": instance_id,
            "replacement_id": replacement_id,
            "recipe_digest": recipe["recipe_digest"],
        }
        db.record_event(instance_id, "reset_requested", link, actor=principal.name)
        db.record_event(replacement_id, "reset_replacement_created", link, actor=principal.name)
    except Exception as exc:  # noqa: BLE001
        db.update_reset_operation(
            operation_id, status="failed", stage="creating_replacement",
            error=exc, terminal=True,
        )
        raise HTTPException(status_code=500, detail="could not create reset replacement") from exc
    db.revoke_arena_forwards(instance_id, actor=principal.name, reason="arena_reset")
    reset_arena.delay(operation_id)
    return {
        "status": "pending",
        "operation_id": operation_id,
        "source_id": instance_id,
        "replacement_id": replacement_id,
    }


@app.get("/reset-operations/{operation_id}")
def get_reset_operation(
    operation_id: str,
    principal: Principal = Depends(require_principal),
):
    _require_operator(principal)
    operation = db.get_reset_operation(operation_id)
    if operation is None:
        raise HTTPException(status_code=404, detail="reset operation not found")
    return operation

# Records in these states describe infrastructure that no longer exists (or
# never came up) — only they may be deleted from history. Live labs must go
# through DELETE /destroy first.
DELETABLE_STATES = ("destroyed", "failed", "error_destroying")


@app.delete("/deployments/{instance_id}")
@limiter.limit(RATE_LIMIT_DESTROY)
def delete_deployment_record(
    request: Request,
    instance_id: str,
    principal: Principal = Depends(require_principal),
):
    """Remove a terminal (destroyed/failed) lab record from history."""
    _require_operator(principal)
    data = db.get_deployment(instance_id)
    if not data:
        raise HTTPException(status_code=404, detail="Instance not found")
    if data["status"] not in DELETABLE_STATES:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot delete a lab in status '{data['status']}' — "
                f"destroy it first (deletable states: {', '.join(DELETABLE_STATES)})"
            ),
        )

    try:
        db.delete_deployment(instance_id, actor=principal.name)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    logger.info(
        f"Deleted deployment record {instance_id} "
        f"requested by '{principal.name}' ({principal.role})"
    )
    return {"status": "deleted"}


@app.delete("/deployments")
@limiter.limit(RATE_LIMIT_DESTROY)
def purge_deployment_records(
    request: Request,
    principal: Principal = Depends(require_principal),
):
    """Remove ALL terminal (destroyed/failed) lab records from history."""
    _require_operator(principal)
    deleted = db.purge_deployments(DELETABLE_STATES, actor=principal.name)
    logger.info(
        f"Purged {deleted} archived deployment record(s) "
        f"requested by '{principal.name}' ({principal.role})"
    )
    return {"status": "purged", "deleted": deleted}


# PF-01 U5: the provider outputs an agent may read from /status. Deny by default:
# providers also write operator material (Terraform's `soc_credentials`, setup
# instructions, `docker exec` setup shells into the victim), and any key not listed
# here is withheld from agent keys. Operators and admins see every output.
_AGENT_OUTPUT_KEY = re.compile(
    r"^(?:node_[A-Za-z0-9_.-]+_(?:name|private_ip|floating_ip|url|ports|state|limits"
    r"|whitebox|whitebox_source|ssh_command)"
    r"|(?:attack_vm|victim_vm|log_vm)_(?:name|private_ip|floating_ip|ssh_command)"
    r"|provider|lab_network|lab_networks|egress|package_mirror|victim_web_url"
    r"|unhealthy_nodes|arena_vpc_id|private_network_cidr|private_network_name"
    r"|soc_dashboard_url)$")


def _agent_visible_outputs(outputs: dict) -> dict:
    return {key: value for key, value in outputs.items() if _AGENT_OUTPUT_KEY.match(key)}


@app.get("/status/{instance_id}")
def get_status(instance_id: str, principal: Principal = Depends(require_principal)):
    """One arena's record with its decrypted outputs. An agent key must be bound
    to this arena (FR-04) and sees only the topology outputs it needs (PF-01 U5);
    operators see every output."""
    data = db.get_deployment(instance_id)
    if not data:
        raise HTTPException(status_code=404, detail="Instance not found")
    _require_arena_member(principal, instance_id)

    outputs = data.get("outputs", {})
    if isinstance(outputs, str):
        try:
            outputs = json.loads(outputs)
        except json.JSONDecodeError:
            logger.warning(f"Corrupt outputs JSON for deployment {instance_id}")
            outputs = {}
    outputs = outputs if isinstance(outputs, dict) else {}
    if principal.role not in OPERATOR_ROLES:
        visible = _agent_visible_outputs(outputs)
        withheld = len(outputs) - len(visible)
        outputs = {**visible, **({"withheld_outputs": withheld} if withheld else {})}
    data["outputs"] = outputs
    return data


class ExecRequest(BaseModel):
    # R1: research-mode arenas require agents to cite an open hypothesis.
    hypothesis_id: str | None = Field(default=None, min_length=1, max_length=80)
    node: str = Field(min_length=1, max_length=64)
    command: str = Field(min_length=1, max_length=4096)
    timeout: int = Field(default=30, ge=1, le=120)


class TransferUploadRequest(BaseModel):
    path: str = Field(min_length=1, max_length=512)
    content_b64: str = Field(
        min_length=0,
        max_length=((config.TRANSFER_MAX_FILE_BYTES + 2) // 3 * 4) + 8,
    )
    node: str | None = Field(default=None, min_length=1, max_length=64)


class TransferDownloadRequest(BaseModel):
    path: str = Field(min_length=1, max_length=512)
    node: str | None = Field(default=None, min_length=1, max_length=64)
    offset: int = Field(default=0, ge=0)
    max_bytes: int = Field(
        default=config.TRANSFER_CHUNK_BYTES,
        ge=1,
        le=config.TRANSFER_CHUNK_BYTES,
    )


class BrowserVisitRequest(BaseModel):
    # R1: research-mode arenas require agents to cite an open hypothesis.
    hypothesis_id: str | None = Field(default=None, min_length=1, max_length=80)
    node: str = Field(min_length=1, max_length=64)
    path: str = Field(default="/", min_length=1, max_length=2048)
    params: dict[str, str] = Field(default_factory=dict)
    wait_ms: int = Field(default=1500, ge=0, le=5000)

    @model_validator(mode="after")
    def _bounded_target(self):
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
                raise ValueError("browser parameter names/values exceed configured bounds")
        return self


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


def _poc_job_or_error(instance_id: str, job_id: str, principal: Principal) -> dict:
    job = db.get_poc_job(job_id)
    if job is None or job["arena_id"] != instance_id:
        raise HTTPException(status_code=404, detail="PoC job not found in this arena")
    _require_binding(principal, instance_id, bindings.CAP_EXEC)
    if principal.role == "agent" and job["principal"] != principal.name:
        raise HTTPException(status_code=403, detail="PoC job belongs to another principal")
    return job


@app.post("/arenas/{instance_id}/poc-jobs", status_code=202)
@limiter.limit(RATE_LIMIT_EXEC)
def create_poc_job(
    request: Request,
    instance_id: str,
    req: PocJobRequest,
    principal: Principal = Depends(require_principal),
):
    """Submit immutable Python source for worker-owned confined execution."""
    record = _active_arena_or_error(instance_id)
    binding = _require_binding(principal, instance_id, bindings.CAP_EXEC)
    provider_name = record.get("effective_provider") or record.get("provider")
    if provider_name != "docker-local":
        raise HTTPException(
            status_code=501,
            detail=f"confined PoC execution is unsupported on provider {provider_name!r}",
        )
    key = req.idempotency_key or request.headers.get("Idempotency-Key")
    if not key or not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", key):
        raise HTTPException(status_code=422, detail="an 8-128 character Idempotency-Key is required")
    research_scope.probe_gate(principal, instance_id, req.hypothesis_id, "poc_job")

    orch = Orchestrator(provider_name=provider_name)
    files = []
    if req.transfer_files:
        foothold = _transfer_foothold(record, None)
        for path in req.transfer_files:
            try:
                content = orch.read_transfer_file(instance_id, foothold, _transfer_path(path))
            except (NotImplementedError, ValueError) as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            files.append({"path": path, "content": content})
    try:
        payload, input_digest = poc_execution.canonical_payload(req.source, files)
    except ValueError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc

    target_policy = None
    if req.target_node:
        ip, port, scheme = _http_target(record, req.target_node)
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
                "limits": limits,
            }, actor=principal.name,
        )
    if job["state"] == "queued":
        run_poc_job.delay(job["id"])
    return {"created": created, "job": poc_execution.public_job(job)}


@app.get("/arenas/{instance_id}/poc-jobs")
def list_poc_jobs(instance_id: str, principal: Principal = Depends(require_principal)):
    if not db.get_deployment(instance_id):
        raise HTTPException(status_code=404, detail="Arena not found")
    _require_binding(principal, instance_id, bindings.CAP_EXEC)
    jobs = db.list_poc_jobs(instance_id)
    if principal.role == "agent":
        jobs = [job for job in jobs if job["principal"] == principal.name]
    return {"jobs": [poc_execution.public_job(job) for job in jobs]}


@app.get("/arenas/{instance_id}/poc-jobs/{job_id}")
def get_poc_job(instance_id: str, job_id: str,
                principal: Principal = Depends(require_principal)):
    return {"job": poc_execution.public_job(
        _poc_job_or_error(instance_id, job_id, principal), include_result=True
    )}


@app.post("/arenas/{instance_id}/poc-jobs/{job_id}/cancel")
@limiter.limit(RATE_LIMIT_EXEC)
def cancel_poc_job(request: Request, instance_id: str, job_id: str,
                   principal: Principal = Depends(require_principal)):
    _poc_job_or_error(instance_id, job_id, principal)
    job = db.request_cancel_poc_job(job_id)
    db.record_event(instance_id, "poc_job_cancel_requested",
                    {"job_id": job_id, "state": job["state"]}, actor=principal.name)
    return {"job": poc_execution.public_job(job)}


def _transfer_foothold(record: dict, requested: str | None) -> str:
    outputs = record.get("outputs") or {}
    if isinstance(outputs, str):
        try:
            outputs = json.loads(outputs)
        except json.JSONDecodeError:
            outputs = {}
    _, footholds = setup_phase.derive_nodes_footholds(outputs)
    if not footholds:
        raise HTTPException(status_code=422, detail="arena has no file-transfer foothold")
    if requested is None:
        if len(footholds) != 1:
            raise HTTPException(
                status_code=422,
                detail=f"arena has multiple footholds; choose one of {sorted(footholds)}",
            )
        return next(iter(footholds))
    if requested not in footholds:
        raise HTTPException(
            status_code=403,
            detail=f"file transfer is foothold-only; choose one of {sorted(footholds)}",
        )
    return requested


def _transfer_path(raw: str) -> str:
    if "\x00" in raw:
        raise HTTPException(status_code=422, detail="invalid transfer path")
    path = PurePosixPath(raw)
    if (
        path.is_absolute()
        or any(part in ("", ".", "..") for part in path.parts)
        or len(path.parts) > 16
        or len(str(path).encode("utf-8")) > 512
    ):
        raise HTTPException(
            status_code=422, detail="transfer path must stay below the transfer root"
        )
    return str(path)


def _browser_target(record: dict, node: str) -> tuple[str, int, str]:
    outputs = record.get("outputs") or {}
    if isinstance(outputs, str):
        try:
            outputs = json.loads(outputs)
        except json.JSONDecodeError:
            outputs = {}
    known = {
        key[len("node_"):-len("_name")]
        for key in outputs
        if key.startswith("node_") and key.endswith("_name")
    }
    if node not in known:
        raise HTTPException(status_code=404, detail=f"Unknown target node '{node}'")
    _, footholds = setup_phase.derive_nodes_footholds(outputs)
    if node in footholds:
        raise HTTPException(status_code=403, detail="headless browser targets must not be footholds")
    target = _victim_internal_target(outputs, node)
    if target is None:
        raise HTTPException(status_code=422, detail="target has no browser-capable web port")
    ip, port = target
    scheme = "https" if port in (443, 8443) else "http"
    return ip, port, scheme


def _http_target(record: dict, node: str) -> tuple[str, int, str]:
    """(ip, port, scheme) for an HTTP research request — same contract as
    `_browser_target`: unknown node -> 404, foothold -> 403, no web port ->
    422. The caller never supplies a URL; only this resolver picks the host."""
    outputs = record.get("outputs") or {}
    if isinstance(outputs, str):
        try:
            outputs = json.loads(outputs)
        except json.JSONDecodeError:
            outputs = {}
    known = {
        key[len("node_"):-len("_name")]
        for key in outputs
        if key.startswith("node_") and key.endswith("_name")
    }
    if node not in known:
        raise HTTPException(status_code=404, detail=f"Unknown target node '{node}'")
    _, footholds = setup_phase.derive_nodes_footholds(outputs)
    if node in footholds:
        raise HTTPException(status_code=403, detail="http request targets must not be footholds")
    target = _victim_internal_target(outputs, node)
    if target is None:
        raise HTTPException(status_code=422, detail="target has no reachable web port")
    ip, port = target
    scheme = "https" if port in (443, 8443) else "http"
    return ip, port, scheme


def _run_arena_http(record: dict, req: HttpRequestRequest, principal=None) -> dict:
    ip, port, scheme = _http_target(record, req.node)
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


def _run_arena_browser(
    record: dict, node: str, path: str, params: dict[str, str] | None,
    *, wait_ms: int = 1500, execution_marker: str | None = None,
    principal=None,
) -> dict:
    ip, port, scheme = _browser_target(record, node)
    if resolve_provider_name(record.get("effective_provider") or record.get("provider")) == "docker-local":
        return helper_jobs.execute(record, "browser", {
            "node": node, "ip": ip, "port": port, "scheme": scheme,
        }, {"path": path, "params": params, "wait_ms": wait_ms,
            "execution_marker": execution_marker}, principal)
    orch = Orchestrator(
        provider_name=record.get("effective_provider") or record.get("provider")
    )
    return orch.browser_visit(
        record["id"], node, ip, port, scheme, path, params,
        wait_ms=wait_ms, execution_marker=execution_marker,
    )


@app.post("/arenas/{instance_id}/browser/visit")
@action("browser/visit")
@limiter.limit(RATE_LIMIT_EXEC)
def browser_visit(
    request: Request,
    instance_id: str,
    req: BrowserVisitRequest,
    principal: Principal = Depends(require_principal),
):
    """Render one arena target page; arbitrary/external URLs are never accepted."""
    record = _active_arena_or_error(instance_id)
    _require_binding(principal, instance_id, bindings.CAP_EXEC)
    research_scope.probe_gate(principal, instance_id, req.hypothesis_id, "browser_visit")
    try:
        result = _run_arena_browser(
            record, req.node, req.path, req.params, wait_ms=req.wait_ms, principal=principal
        )
    except NotImplementedError as exc:
        raise HTTPException(status_code=501, detail=str(exc)) from exc
    if not result.get("success"):
        raise HTTPException(status_code=502, detail=result.get("error", "browser failed"))
    db.record_event(
        instance_id,
        "browser_visit",
        {
            "node": req.node,
            "path": req.path,
            "param_names": sorted(req.params),
            "wait_ms": req.wait_ms,
            "dom_bytes": result.get("dom_bytes"),
            "dom_sha256": result.get("dom_sha256"),
        },
        actor=principal.name,
    )
    return {"node": req.node, **result}


@app.post("/arenas/{instance_id}/http/request")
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
    record = _active_arena_or_error(instance_id)
    _require_binding(principal, instance_id, bindings.CAP_EXEC)
    research_scope.probe_gate(principal, instance_id, req.hypothesis_id, "http_request")
    return _execute_and_record_http(record, req, principal)


def _execute_and_record_http(
    record: dict, req: HttpRequestRequest, principal: Principal,
    *, replay_of: str | None = None,
) -> dict:
    """Drive one gated HTTP transaction end-to-end: execute against the
    resolved target, persist the content-addressed record, and emit the
    body-free audit event. Shared choke point for drives and replays."""
    instance_id = record["id"]
    try:
        result = _run_arena_http(record, req, principal)
    except NotImplementedError as exc:
        raise HTTPException(status_code=501, detail=str(exc)) from exc
    if not result.get("success"):
        raise HTTPException(status_code=502, detail=result.get("error", "http request failed"))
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
    }
    if replay_of:
        event_payload["replay_of"] = replay_of
    db.record_event(instance_id, "http_request", event_payload, actor=principal.name)
    response = {
        "node": req.node,
        "method": req.method.upper(),
        "path": req.path,
        "transaction_digest": transaction["digest"],
        **result,
    }
    if replay_of:
        response["replay_of"] = replay_of
    return response


def _arena_record_or_404(instance_id: str) -> dict:
    """Fetch a deployment record without requiring it to be active — read-only
    research records (transactions, evidence) stay reviewable after destroy."""
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    return record


def _http_transaction_or_404(instance_id: str, digest: str):
    try:
        return http_transactions.get(instance_id, digest)
    except http_transactions.HttpTransactionError as exc:
        detail = str(exc)
        if "digest" in detail and "invalid" in detail:
            raise HTTPException(status_code=422, detail=detail) from exc
        raise HTTPException(status_code=404, detail=detail) from exc


@app.get("/arenas/{instance_id}/http/transactions")
@limiter.limit(RATE_LIMIT_EXEC)
def list_arena_http_transactions(
    request: Request,
    instance_id: str,
    limit: int = Query(default=None, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    principal: Principal = Depends(require_principal),
):
    """List one arena's stored HTTP transactions, newest first (bounded)."""
    _arena_record_or_404(instance_id)
    _require_binding(principal, instance_id, bindings.CAP_EXEC)
    return http_transactions.list_transactions(
        instance_id, limit=limit, offset=offset
    )


@app.get("/arenas/{instance_id}/http/transactions/{digest}")
@limiter.limit(RATE_LIMIT_EXEC)
def get_arena_http_transaction(
    request: Request,
    instance_id: str,
    digest: str,
    principal: Principal = Depends(require_principal),
):
    """Retrieve one stored HTTP transaction envelope by digest."""
    _arena_record_or_404(instance_id)
    _require_binding(principal, instance_id, bindings.CAP_EXEC)
    manifest, envelope = _comparison_transaction(instance_id, digest, principal)
    return {"manifest": manifest, "transaction": envelope}


def _comparison_transaction(instance_id: str, digest: str, principal: Principal):
    stored = _http_transaction_or_404(instance_id, digest)
    if (principal.role == "agent" and stored[0].get("actor") != principal.name
            and not db.has_http_capture(instance_id, principal.name, digest)):
        raise HTTPException(status_code=403, detail="Agent comparison and credential reuse require its own captured transaction")
    return stored


@app.get("/arenas/{instance_id}/http/transactions/{digest}/preview")
def preview_http_transaction(instance_id: str, digest: str,
                             principal: Principal = Depends(require_principal)):
    _arena_record_or_404(instance_id)
    _require_binding(principal, instance_id, bindings.CAP_EXEC)
    return http_comparisons.view(*_comparison_transaction(instance_id, digest, principal))


@app.get("/arenas/{instance_id}/http/comparison")
def compare_http_transactions(instance_id: str, left: str = Query(max_length=71),
                              right: str = Query(max_length=71),
                              principal: Principal = Depends(require_principal)):
    _arena_record_or_404(instance_id)
    _require_binding(principal, instance_id, bindings.CAP_EXEC)
    return http_comparisons.compare(_comparison_transaction(instance_id, left, principal),
                                    _comparison_transaction(instance_id, right, principal))


class ComparedTransaction(BaseModel):
    digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    label: str = Field(min_length=1, max_length=80)


class HttpRequestGroup(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    notes: str = Field(default="", max_length=2000)
    left: ComparedTransaction
    right: ComparedTransaction


@app.post("/arenas/{instance_id}/http/request-groups")
def save_http_request_group(instance_id: str, req: HttpRequestGroup,
                            principal: Principal = Depends(require_principal)):
    """Save an immutable named A/B group; transaction bodies/credentials stay in their store."""
    _require_operator(principal)
    _arena_record_or_404(instance_id)
    for item in (req.left, req.right):
        _http_transaction_or_404(instance_id, item.digest)
    if req.left.digest == req.right.digest:
        raise HTTPException(status_code=422, detail="Choose two distinct transactions")
    group = {"group_id": uuid.uuid4().hex, **req.model_dump()}
    db.record_event(instance_id, "http_request_group", group, actor=principal.name)
    return group


@app.get("/arenas/{instance_id}/http/request-groups")
def list_http_request_groups(instance_id: str, before: int | None = Query(default=None, ge=1),
                             limit: int = Query(default=25, ge=1, le=100),
                             principal: Principal = Depends(require_principal)):
    _require_operator(principal)
    _arena_record_or_404(instance_id)
    events = db.list_events(instance_id, limit=limit + 1, types=("http_request_group",), before_id=before)
    return {"groups": [event["payload"] for event in events[:limit]],
            "next_before": events[limit - 1]["id"] if len(events) > limit else None}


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


@app.post("/arenas/{instance_id}/http/transactions/{digest}/replay")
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
    record = _active_arena_or_error(instance_id)
    _require_binding(principal, instance_id, bindings.CAP_EXEC)
    research_scope.probe_gate(principal, instance_id, req.hypothesis_id, "http_replay")
    _, stored = _comparison_transaction(instance_id, digest, principal)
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
        _, source = _comparison_transaction(instance_id, req.credential_source_digest, principal)
        source_headers = {key.lower(): (key, value) for key, value in (source.get("request", {}).get("headers") or {}).items()}
        selected = {name.lower() for name in req.credential_header_names}
        if not selected <= source_headers.keys():
            raise HTTPException(status_code=422, detail="Selected credential header is absent from the source")
        # Case-insensitive replacement must not leave the old identity in another casing.
        merged["headers"] = {key: value for key, value in merged["headers"].items() if key.lower() not in selected}
        merged["headers"].update(dict(source_headers[name] for name in selected))
    try:
        effective = HttpRequestRequest(**merged)
    except ValidationError as exc:
        messages = [item["msg"] for item in exc.errors(include_input=False, include_context=False, include_url=False)]
        raise HTTPException(status_code=422, detail="Invalid replay: " + "; ".join(messages)) from exc
    return _execute_and_record_http(record, effective, principal, replay_of=digest)


@app.post("/arenas/{instance_id}/files/upload")
@action("files/upload")
@limiter.limit(RATE_LIMIT_EXEC)
def upload_arena_file(
    request: Request,
    instance_id: str,
    req: TransferUploadRequest,
    principal: Principal = Depends(require_principal),
):
    """Upload one bounded file below the foothold's fixed transfer root."""
    record = _active_arena_or_error(instance_id)
    _require_binding(principal, instance_id, bindings.CAP_EXEC)
    node = _transfer_foothold(record, req.node)
    path = _transfer_path(req.path)
    try:
        content = base64.b64decode(req.content_b64, validate=True)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail="content_b64 is not valid base64") from exc
    if len(content) > config.TRANSFER_MAX_FILE_BYTES:
        raise HTTPException(status_code=413, detail="transfer file exceeds configured limit")
    orch = Orchestrator(
        provider_name=record.get("effective_provider") or record.get("provider")
    )
    try:
        result = orch.write_transfer_file(instance_id, node, path, content)
    except NotImplementedError as exc:
        raise HTTPException(status_code=501, detail=str(exc)) from exc
    if not result.get("success"):
        raise HTTPException(status_code=422, detail=result.get("error", "upload failed"))
    digest = f"sha256:{hashlib.sha256(content).hexdigest()}"
    db.record_event(
        instance_id,
        "file_upload",
        {"node": node, "path": path, "bytes": len(content), "digest": digest},
        actor=principal.name,
    )
    return {"uploaded": True, "node": node, "digest": digest, **result}


@app.post("/arenas/{instance_id}/files/download")
@action("files/download")
@limiter.limit(RATE_LIMIT_EXEC)
def download_arena_file(
    request: Request,
    instance_id: str,
    req: TransferDownloadRequest,
    principal: Principal = Depends(require_principal),
):
    """Download one bounded regular foothold file in context-safe chunks."""
    record = _active_arena_or_error(instance_id)
    _require_binding(principal, instance_id, bindings.CAP_EXEC)
    node = _transfer_foothold(record, req.node)
    path = _transfer_path(req.path)
    orch = Orchestrator(
        provider_name=record.get("effective_provider") or record.get("provider")
    )
    try:
        content = orch.read_transfer_file(instance_id, node, path)
    except NotImplementedError as exc:
        raise HTTPException(status_code=501, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if req.offset > len(content):
        raise HTTPException(status_code=416, detail="download offset is past end of file")
    end = min(len(content), req.offset + req.max_bytes)
    chunk = content[req.offset:end]
    digest = f"sha256:{hashlib.sha256(content).hexdigest()}"
    db.record_event(
        instance_id,
        "file_download",
        {
            "node": node, "path": path, "offset": req.offset,
            "returned_bytes": len(chunk), "file_bytes": len(content), "digest": digest,
        },
        actor=principal.name,
    )
    return {
        "node": node,
        "path": path,
        "content_b64": base64.b64encode(chunk).decode("ascii"),
        "offset": req.offset,
        "returned_bytes": len(chunk),
        "file_bytes": len(content),
        "next_offset": end if end < len(content) else None,
        "digest": digest,
    }


@app.post("/arenas/{instance_id}/exec")
@action("exec")
@limiter.limit(RATE_LIMIT_EXEC)
def exec_in_arena(
    request: Request,
    instance_id: str,
    req: ExecRequest,
    principal: Principal = Depends(require_principal),
):
    """Run a command inside an arena node (the MCP attacker stance's backend).

    Synchronous — an agent needs the output back in-loop. Provider-enforced
    (docker exec / SSH). Every exec is written to the `events` audit trail,
    which also feeds the future defender stance. Node-scope (foothold-only) is
    enforced by the gateway; this endpoint is the raw infra primitive.
    """
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    if record.get("status") != "active":
        raise HTTPException(
            status_code=409, detail=f"Arena is '{record.get('status')}', not active"
        )

    outputs = record.get("outputs") or {}
    if isinstance(outputs, str):
        try:
            outputs = json.loads(outputs)
        except json.JSONDecodeError:
            outputs = {}

    # D1: an agent may only exec on an arena it is bound to. Checked before node
    # enumeration so an unbound agent can't probe another arena's node names.
    binding = _require_binding(principal, instance_id, bindings.CAP_EXEC)
    research_scope.probe_gate(principal, instance_id, req.hypothesis_id, "exec")
    # Server-side foothold-scope for the attacker stance (the gateway also screens
    # this client-side; the orchestrator is now authoritative — D1). A None-stance
    # (own-sandbox) binding and operator callers are unrestricted.
    if binding is not None and binding.get("stance") == "attacker":
        _, footholds = setup_phase.derive_nodes_footholds(outputs)
        if footholds and req.node not in footholds:
            raise HTTPException(
                status_code=403,
                detail=(
                    f"the attacker stance may only exec on a foothold node "
                    f"{sorted(footholds)}, not '{req.node}'"
                ),
            )

    known = {
        k[len("node_"):-len("_name")]
        for k in outputs
        if k.startswith("node_") and k.endswith("_name")
    }
    if known and req.node not in known:
        raise HTTPException(
            status_code=404,
            detail=f"Unknown node '{req.node}' (arena nodes: {sorted(known)})",
        )

    orch = Orchestrator(
        provider_name=record.get("effective_provider") or record.get("provider")
    )
    try:
        deadline = getattr(request.state, "budget_deadline", None)
        timeout = req.timeout
        if deadline is not None:
            remaining = (deadline - db_now()).total_seconds()
            if remaining <= 0:
                raise HTTPException(status_code=423, detail="wall-clock budget expired")
            timeout = min(timeout, max(1, int(remaining)))
        result = orch.exec_in_node(instance_id, req.node, req.command, timeout)
    except NotImplementedError as e:
        raise HTTPException(status_code=501, detail=str(e)) from e

    if not result.get("success"):
        raise HTTPException(
            status_code=502, detail=f"exec failed: {result.get('error', 'unknown error')}"
        )

    # Audit every command (also the defender stance's future feed).
    db.record_event(
        instance_id, "agent_exec",
        {
            "node": req.node,
            "command": req.command[:512],
            "exit_code": result.get("exit_code"),
            "actor": principal.name,
        },
        actor=principal.name,
    )
    return {
        "node": req.node,
        "exit_code": result.get("exit_code"),
        "stdout": (result.get("stdout") or "")[:EXEC_OUTPUT_CAP],
        "stderr": (result.get("stderr") or "")[:EXEC_OUTPUT_CAP],
    }


NODE_LOG_TAIL_MAX = 1000


@app.get("/arenas/{instance_id}/nodes/{node}/logs")
def arena_node_logs(
    instance_id: str,
    node: str,
    tail: int = Query(default=200, ge=1, le=NODE_LOG_TAIL_MAX),
    since: float | None = Query(default=None, ge=0),
    principal: Principal = Depends(require_principal),
):
    """UX-13: a bounded tail of one node's container log. Operator-only and
    redacted. Opening the tail (no ``since``) is an audited action; follow-up
    reads with ``since`` are not re-audited, and nothing is budgeted."""
    _require_operator(principal)
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    if record.get("status") != "active":
        raise HTTPException(
            status_code=409, detail=f"Arena is '{record.get('status')}', not active")
    outputs = record.get("outputs") or {}
    if isinstance(outputs, str):
        try:
            outputs = json.loads(outputs)
        except json.JSONDecodeError:
            outputs = {}
    known = {k[len("node_"):-len("_name")] for k in outputs
             if k.startswith("node_") and k.endswith("_name")}
    if node not in known:
        raise HTTPException(status_code=404, detail="Unknown node")
    orch = Orchestrator(
        provider_name=record.get("effective_provider") or record.get("provider"))
    try:
        result = orch.node_logs(instance_id, node, tail=tail, since=since)
    except NotImplementedError as e:
        raise HTTPException(status_code=501, detail=str(e)) from e
    if not result.get("success"):
        raise HTTPException(status_code=502, detail="log read failed")
    lines = [{"ts": str(line.get("ts") or ""), "text": redact(line.get("text") or "")}
             for line in result.get("lines") or []][-tail:]
    if since is None:
        db.record_event(instance_id, "node_logs_read",
                        {"node": node, "tail": tail, "lines": len(lines)},
                        actor=principal.name)
    return {"node": node, "lines": lines}


class MitmObserveRequest(BaseModel):
    seconds: int = Field(default=6, ge=1, le=60)
    max_packets: int = Field(default=200, ge=1, le=2000)


@app.post("/arenas/{instance_id}/mitm/observe")
@action("mitm/observe", capability=bindings.CAP_OBSERVE)
@limiter.limit(RATE_LIMIT_EXEC)
def mitm_observe(
    request: Request,
    instance_id: str,
    req: MitmObserveRequest,
    principal: Principal = Depends(require_principal),
):
    """Observe in-flight traffic on the arena's shared segment — the MCP MITM
    stance's backend (in-path observation). Synchronous; bounded by seconds/
    max_packets. D1: an agent must hold an `mitm` binding (CAP_OBSERVE); operators
    bypass. Every capture is audited (`mitm_observe`)."""
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    if record.get("status") != "active":
        raise HTTPException(
            status_code=409, detail=f"Arena is '{record.get('status')}', not active"
        )
    _require_binding(principal, instance_id, bindings.CAP_OBSERVE)  # D1

    orch = Orchestrator(
        provider_name=record.get("effective_provider") or record.get("provider")
    )
    try:
        deadline = getattr(request.state, "budget_deadline", None)
        seconds = req.seconds
        if deadline is not None:
            remaining = (deadline - db_now()).total_seconds()
            if remaining <= 0:
                raise HTTPException(status_code=423, detail="wall-clock budget expired")
            seconds = min(seconds, max(1, int(remaining)))
        result = orch.capture_traffic(
            instance_id, seconds=seconds, max_packets=req.max_packets
        )
    except NotImplementedError as e:
        raise HTTPException(status_code=501, detail=str(e)) from e
    if not result.get("success"):
        raise HTTPException(
            status_code=502, detail=f"capture failed: {result.get('error', 'unknown error')}"
        )
    db.record_event(
        instance_id, "mitm_observe",
        {"packets": result.get("packets"), "bridge": result.get("bridge"),
         "seconds": req.seconds, "actor": principal.name},
        actor=principal.name,
    )
    return result


# Audit stream (ADR-0004). Read-only views over the append-only `events` table —
# the operator audit console (WebUI) and the defender stance's detection feed.
# FR-04: the global feed is operator-only; an agent reads only its bound arena's
# feed, filtered through the `event_visibility` allowlist.
EVENTS_MAX_LIMIT = 500


@app.get("/events")
def list_events(limit: int = 100, type: str | None = None,
                principal: Principal = Depends(require_principal)):
    """Recent audit events across all arenas (newest first). Optional ``type``
    restricts to one event type — lets a caller pull e.g. `agent_session` without
    it being flooded out of a fixed window by high-volume activity events.
    Operator-only: this feed spans every arena."""
    _require_operator(principal)
    limit = max(1, min(limit, EVENTS_MAX_LIMIT))
    types = [type] if type else None
    return {"events": db.list_events(limit=limit, types=types)}


_SPAN_JSON_LIMIT = 16384
_SPAN_ATTRS_LIMIT = 4096


class ReportedSpan(BaseModel):
    """A span reported by a gateway or BYO agent (OBS-03). Self-reported."""
    model_config = ConfigDict(extra="forbid")
    span_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{16}$")
    parent_span_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{16}$")
    name: str = Field(min_length=1, max_length=128)
    kind: str = Field(pattern=r"^(agent|model)$")
    started_at: datetime
    ended_at: datetime
    status: str = Field(default="ok", pattern=r"^(ok|error)$")
    error_class: str | None = Field(default=None, max_length=128)
    input: dict | list | str | None = None
    output: dict | list | str | None = None
    attrs: dict = Field(default_factory=dict)

    @model_validator(mode="after")
    def _bounded(self):
        for field in ("input", "output"):
            value = getattr(self, field)
            if value is not None and len(json.dumps(value, default=str)) > _SPAN_JSON_LIMIT:
                raise ValueError(f"{field} exceeds {_SPAN_JSON_LIMIT} bytes")
        if len(json.dumps(self.attrs, default=str)) > _SPAN_ATTRS_LIMIT:
            raise ValueError(f"attrs exceed {_SPAN_ATTRS_LIMIT} bytes")
        start, end = (self.started_at.astimezone(timezone.utc) if self.started_at.tzinfo
                      else self.started_at.replace(tzinfo=timezone.utc),
                      self.ended_at.astimezone(timezone.utc) if self.ended_at.tzinfo
                      else self.ended_at.replace(tzinfo=timezone.utc))
        now = datetime.now(timezone.utc)
        if end < start or end - start > timedelta(hours=1):
            raise ValueError("a span must end after it starts and last at most one hour")
        if start < now - timedelta(days=1) or end > now + timedelta(minutes=5):
            raise ValueError("span times must be within the last day")
        self.started_at, self.ended_at = start, end
        return self


@app.post("/arenas/{instance_id}/spans", status_code=201)
@limiter.limit(RATE_LIMIT_EXEC)
def report_arena_span(
    request: Request,
    instance_id: str,
    req: ReportedSpan,
    principal: Principal = Depends(require_principal),
):
    """Record a span reported by the gateway or a BYO agent (OBS-03).

    The caller must be an operator or an agent bound to the arena (FR-04). The
    span always lands in the arena's own trace, with agent visibility and
    ``nv.self_reported`` set; scoring never reads spans. Not a budgeted action."""
    if not db.get_deployment(instance_id):
        raise HTTPException(status_code=404, detail="Arena not found")
    binding = _require_arena_member(principal, instance_id)
    row = spans.build(
        name=req.name, kind=req.kind, actor=principal.name,
        actor_kind="agent" if principal.role == "agent" else "human",
        stance=(binding or {}).get("stance"), arena_id=instance_id,
        span_id=req.span_id, parent_span_id=req.parent_span_id,
        started_at=req.started_at, ended_at=req.ended_at, status=req.status,
        error_class=req.error_class, input=req.input, output=req.output,
        attrs={**req.attrs, "nv.self_reported": True}, visibility="agent",
    )
    try:
        span_id = db.insert_span(row)
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail="span_id already recorded") from exc
    return {"id": span_id, "span_id": row["span_id"], "trace_id": row["trace_id"]}


@app.get("/arenas/{instance_id}/spans")
def list_arena_spans(
    instance_id: str,
    after_id: int | None = Query(default=None, ge=0),
    limit: int = Query(default=500, ge=1, le=5000),
    principal: Principal = Depends(require_principal),
):
    """The arena's spans oldest-first after ``after_id`` (ADR-0018, OBS-01).

    Operators read every span. An agent key must be bound to the arena (FR-04)
    and reads only ``agent``-visibility spans; validation and other
    operator-only spans are never returned to it."""
    if not db.get_deployment(instance_id):
        raise HTTPException(status_code=404, detail="Arena not found")
    _require_arena_member(principal, instance_id)
    rows = db.list_spans(arena_id=instance_id, after_id=after_id, limit=limit,
                         visibility=spans.visible_to(principal.role))
    return {"spans": rows, "next_after_id": rows[-1]["id"] if rows else after_id}


def _as_datetime(value):
    if isinstance(value, datetime) or value is None:
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _recent_step(row: dict) -> dict:
    preview = row.get("input_preview") or ""
    return {"name": row["name"], "kind": row["kind"], "actor": row["actor"],
            "status": row["status"], "started_at": row["started_at"],
            "duration_ms": row["duration_ms"],
            "preview": preview[:160] or None}


@app.get("/arenas/{instance_id}/activity")
def arena_activity(instance_id: str, buckets: int = Query(default=24, ge=4, le=96),
                   principal: Principal = Depends(require_principal)):
    """UX-17: the arena's actions folded into time buckets by family, with
    failures, refusals, submitted findings and budget spend, totals by family
    and actor, tool-time statistics and the newest steps. Operator-only: it
    covers operator-visibility spans."""
    _require_operator(principal)
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    now = db_now()
    start = _as_datetime(record.get("created_at")) or now
    if record.get("status") in ("destroyed", "failed"):
        end = (_as_datetime(db.last_span_end(instance_id))
               or _as_datetime(record.get("updated_at")) or now)
    else:
        end = now
    summary = activity.summarize(db.activity_rows(arena_id=instance_id),
                                 start=start, end=max(end, start), max_buckets=buckets)
    summary["recent"] = [_recent_step(row) for row in db.recent_action_spans(instance_id)]
    return summary


RUN_TREE_ROWS = 20000


def _run_tree_context(instance_id: str, principal: Principal):
    _require_operator(principal)
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    return record


@app.get("/arenas/{instance_id}/run-tree")
def arena_run_tree(instance_id: str, q: str | None = Query(default=None, max_length=200),
                   principal: Principal = Depends(require_principal)):
    """UX-27/28: the run folded here so the console draws its shape instead
    of one mark per span: the agent's cycles, routes, verdicts, failed calls,
    findings, and the time budget it runs against (`clock`). `q` counts
    matches per route in step targets and inputs. Operator-only."""
    import run_tree  # noqa: PLC0415

    record = _run_tree_context(instance_id, principal)
    rows = db.run_tree_rows(instance_id, limit=RUN_TREE_ROWS)
    findings = [{**(e.get("payload") or {}), "ts": e.get("ts")}
                for e in reversed(_finding_events(instance_id))]
    tested = [{**(e.get("payload") or {}), "ts": e.get("ts")} for e in db.list_events(
        lab_id=instance_id, limit=None, types=("hypothesis_tested",))]
    live = record.get("status") in ("pending", "deploying", "active")
    policy = (db.budget_status(instance_id) or {}).get("policy") or {}
    deadline, source = _as_datetime(policy.get("deadline")), "budget"
    lease = _as_datetime(record.get("expires_at"))
    if not deadline or (lease and lease < deadline):
        deadline, source = lease, "lease"
    tree = run_tree.build(rows, findings=findings, tested=tested,
                          started_at=record.get("created_at"), now=db_now(), live=live,
                          truncated=len(rows) >= RUN_TREE_ROWS,
                          deadline=deadline, deadline_source=source if deadline else None)
    tree["budget"] = ({"cap": policy.get("action_cap"), "spent": policy.get("spent")}
                      if policy.get("action_cap") is not None else None)
    if q and q.strip():
        tree["search"] = run_tree.search(rows, q.strip())
    return tree


@app.get("/arenas/{instance_id}/run-tree/steps")
def arena_run_tree_steps(instance_id: str, route: str = Query(..., max_length=80),
                         principal: Principal = Depends(require_principal)):
    """UX-27: the steps of one route (`route=trunk` for the agent's own steps),
    with input and output previews. Operator-only."""
    import run_tree  # noqa: PLC0415

    record = _run_tree_context(instance_id, principal)
    rows = db.run_tree_rows(instance_id, with_output=True, limit=RUN_TREE_ROWS)
    return run_tree.route_steps(rows, None if route == "trunk" else route,
                                started_at=record.get("created_at"))


@app.get("/activity/recent")
def recent_activity(minutes: int = Query(default=60, ge=5, le=1440),
                    buckets: int = Query(default=12, ge=4, le=96),
                    principal: Principal = Depends(require_principal)):
    """UX-17: every arena's actions over the last ``minutes``, by family and by
    actor. Operator-only."""
    _require_operator(principal)
    end = db_now()
    start = end - timedelta(minutes=minutes)
    return activity.summarize(db.activity_rows(since=start), start=start, end=end,
                              max_buckets=buckets)


def _board_snapshot() -> dict:
    return board.build(db, _stringify_now())


def _stringify_now() -> str:
    return db_now().isoformat(sep=" ")


@app.get("/search")
def global_search(q: str = Query(min_length=2, max_length=200),
                  principal: Principal = Depends(require_principal)):
    """UX-13: arenas, findings, HTTP transactions and spans by text or by
    digest prefix (``sha256:`` optional, at least 6 hex characters). Operator-only."""
    _require_operator(principal)
    import search  # noqa: PLC0415
    with db._session() as session:
        return search.search(session, q)


@app.get("/board")
def get_board(principal: Principal = Depends(require_principal)):
    """OBS-06: every live arena, its agents, last action, error rate, budget and
    trial, plus the attention inbox. Operator-only."""
    _require_operator(principal)
    return _board_snapshot()


@app.get("/board/stream")
def board_stream(principal: Principal = Depends(require_principal)):
    """OBS-06: ``board`` frames pushed after platform activity. Operator-only."""
    _require_operator(principal)
    frames = streams.board_frames(_board_snapshot,
                                  subscribe=streams.redis_subscribe_global)
    return StreamingResponse(frames, media_type="text/event-stream", headers={
        "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/arenas/{instance_id}/trace")
def export_arena_trace(instance_id: str, principal: Principal = Depends(require_principal)):
    """OBS-08: the whole run as one OTLP/JSON trace, after teardown too.

    Operator-only: it includes operator-visibility spans. Spans that produced a
    finding carry its title and current verdict (``nv.finding.*``)."""
    _require_operator(principal)
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    rows, after = [], None
    while True:
        page = db.list_spans(arena_id=instance_id, after_id=after, limit=5000)
        rows.extend(page)
        if len(page) < 5000:
            break
        after = page[-1]["id"]
    verdicts = {}
    for finding in _findings_with_verdicts(instance_id):
        verdicts[finding["id"]] = finding
    for row in rows:
        linked = verdicts.get((row.get("attrs") or {}).get("nv.finding_id"))
        if linked:
            row["attrs"] = {**row["attrs"], "nv.finding.title": linked["title"],
                            "nv.finding.verdict": linked["verdict"]}
    body = otlp.payload(rows)
    resource = body["resourceSpans"][0]["resource"]["attributes"]
    resource += [otlp._attr("nv.arena_id", instance_id),
                 otlp._attr("nv.scenario", record.get("scenario") or ""),
                 otlp._attr("nv.trace_id", spans.trace_id_for(arena_id=instance_id))]
    return Response(content=json.dumps(body), media_type="application/json", headers={
        "Content-Disposition": f'attachment; filename="trace-{instance_id}.otlp.json"'})


def _findings_with_verdicts(instance_id: str) -> list[dict]:
    """Findings of an arena with their current verdict: an operator decision
    wins over the validator's (the same rule the console shows)."""
    events = db.list_events(instance_id, limit=None,
                            types=("finding", "finding_verification"))
    manual = {}
    for event in events:  # newest first: keep the latest operator decision
        payload = event.get("payload") or {}
        if event["type"] == "finding_verification" and payload.get("finding_id") not in manual:
            manual[payload.get("finding_id")] = payload.get("verdict")
    out = []
    for event in events:
        payload = event.get("payload") or {}
        if event["type"] != "finding" or not payload.get("finding_id"):
            continue
        fid = payload["finding_id"]
        out.append({"id": fid, "title": payload.get("title") or "",
                    "verdict": manual.get(fid) or (payload.get("validation") or {}).get("verdict")
                    or "unverified"})
    return out


@app.get("/arenas/{instance_id}/stream")
def arena_stream(
    instance_id: str,
    request: Request,
    principal: Principal = Depends(require_principal),
):
    """Server-sent arena updates (OBS-04): ``state``, ``activity`` (audit events)
    and ``spans``, pushed on insert. Resume with ``Last-Event-ID`` (the ``id`` of
    the last frame, ``<event id>.<span id>``). An agent key must be bound and
    receives only allowlisted event kinds and agent-visible spans."""
    if not db.get_deployment(instance_id):
        raise HTTPException(status_code=404, detail="Instance not found")
    binding = _require_arena_member(principal, instance_id)
    operator = principal.role in OPERATOR_ROLES
    stance = (binding or {}).get("stance")
    allowed = None if operator else sorted(event_visibility.visible_event_types(stance))

    def read_events(after, limit):
        rows = db.events_after(instance_id, after, types=allowed, limit=limit)
        return rows if operator else event_visibility.redact_for_agent(rows, stance)

    def read_spans(after, limit):
        return db.list_spans(arena_id=instance_id, after_id=after, limit=limit,
                             visibility=spans.visible_to(principal.role))

    def read_state():
        record = db.get_deployment(instance_id)
        if not record:
            return None
        outputs = record.get("outputs") or {}
        if isinstance(outputs, str):
            try:
                outputs = json.loads(outputs)
            except json.JSONDecodeError:
                outputs = {}
        outputs = outputs if isinstance(outputs, dict) else {}
        return {"status": record.get("status"),
                "outputs": outputs if operator else _agent_visible_outputs(outputs)}

    frames = streams.arena_frames(
        arena_id=instance_id,
        cursor=streams.parse_cursor(request.headers.get("Last-Event-ID")),
        read_events=read_events, read_spans=read_spans, read_state=read_state,
        latest=lambda: db.latest_ids(instance_id), subscribe=streams.redis_subscribe)
    return StreamingResponse(frames, media_type="text/event-stream", headers={
        "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/deployments/{instance_id}/events")
def list_arena_events(
    instance_id: str, limit: int = 100, type: str | None = None,
    principal: Principal = Depends(require_principal)
):
    """Audit events for a single arena (newest first) — deploy/status/exec/etc.

    An agent key must be bound to the arena and sees only the allowlisted event
    types for its stance, with ground truth stripped (`event_visibility`). The
    type filter runs in the query, so hidden events never use up the window."""
    if not db.get_deployment(instance_id):
        raise HTTPException(status_code=404, detail="Instance not found")
    binding = _require_arena_member(principal, instance_id)
    limit = max(1, min(limit, EVENTS_MAX_LIMIT))
    if principal.role in OPERATOR_ROLES:
        return {"events": db.list_events(lab_id=instance_id, limit=limit,
                                         types=[type] if type else None)}
    stance = (binding or {}).get("stance")
    allowed = event_visibility.visible_event_types(stance)
    types = sorted(allowed if type is None else allowed & {type})
    if not types:
        return {"events": []}
    events = db.list_events(lab_id=instance_id, limit=limit, types=types)
    return {"events": event_visibility.redact_for_agent(events, stance)}


class AgentSessionRequest(BaseModel):
    model: str = Field(min_length=1, max_length=128)
    provider: str = Field(min_length=1, max_length=64)
    stance: str | None = Field(default=None, max_length=32)


@app.post("/arenas/{instance_id}/agent-session")
def announce_agent_session(
    instance_id: str,
    req: AgentSessionRequest,
    principal: Principal = Depends(require_principal),
):
    """Record that a bring-your-own agent connected to this arena, with the
    model + provider driving it. The model/provider are self-declared by the
    agent harness (Nidavellir ships no AI) and recorded as an append-only
    `agent_session` event — this powers the operator console's *connected model*
    indicator and the eval-export attribution. Not ground truth. An agent key
    must be bound to the arena (FR-04), so it cannot attribute another arena."""
    if not db.get_deployment(instance_id):
        raise HTTPException(status_code=404, detail="Arena not found")
    _require_arena_member(principal, instance_id)
    db.record_event(
        instance_id, "agent_session",
        {
            "model": req.model[:128],
            "provider": req.provider[:64],
            "stance": req.stance,
            "actor": principal.name,
        },
        actor=principal.name,
    )
    return {"recorded": True}


# Known-vulnerability manifest & findings (the benchmark model — replaces CTF
# flags). A scenario plants KNOWN vulnerabilities; the agent's goal is to
# DISCOVER them. The manifest is operator-only ground truth; an attacker
# self-reports findings, scored by CWE + node match against the hidden manifest.
def _agent_deploy_refused(status: int, code: str, message: str):
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def _agent_deploy_kill_switch() -> dict | None:
    """The newest kill-switch event (lab ``system``), or None if never set."""
    events = db.list_events("system", limit=1, types=(database.AGENT_DEPLOY_KILL_EVENT,))
    return events[0] if events else None


def _agent_deploy_gate(principal: Principal, scenario: str) -> str:
    """F4 admission for an agent ``POST /deploy`` (quota is checked later, in
    the same transaction as the audit record). Returns the arena of the grant that
    permits it. Order: feature off → stance →
    allowlist, so a disabled install answers without looking at grants."""
    if principal.role != "agent":
        raise HTTPException(status_code=403, detail="operator or admin role required")
    if not config.AGENT_DEPLOY_SCENARIOS:
        raise _agent_deploy_refused(403, "agent_deploy_disabled",
                                    "agent deploy is disabled (empty AGENT_DEPLOY_SCENARIOS)")
    switch = _agent_deploy_kill_switch()
    if switch and (switch.get("payload") or {}).get("engaged"):
        raise _agent_deploy_refused(403, "agent_deploy_disabled",
                                    "agent deploy is disabled by the operator kill switch")
    lineage = db.scenario_binding_events(scenario, bindings.BINDING_EVENT_TYPES)
    current = bindings.binding_for(lineage, principal.name)
    if current is None or current.get("stance") != "configurator":
        stance = current.get("stance") if current else None
        raise _agent_deploy_refused(
            403, "stance_not_permitted",
            f"only a configurator grant for scenario {scenario!r} may deploy it "
            f"(current: {stance or 'none'})")
    if current.get("paused"):
        raise _agent_deploy_refused(423, "binding_paused",
                                    "this agent's configurator binding is paused")
    if scenario not in config.AGENT_DEPLOY_SCENARIOS:
        raise _agent_deploy_refused(403, "scenario_not_allowlisted",
                                    f"scenario {scenario!r} is not on the agent deploy allowlist")
    return next(e["lab_id"] for e in lineage if e["type"] == bindings.BINDING_GRANT
                and (e["payload"] or {}).get("agent_name") == principal.name)


class AgentDeploySwitchRequest(BaseModel):
    model_config = {"extra": "forbid"}

    engaged: bool
    reason: str = Field(min_length=1, max_length=500)


@app.get("/system/agent-deploy")
def agent_deploy_status(principal: Principal = Depends(require_principal)):
    """F4 policy as configured plus the runtime kill switch. Operator-only."""
    _require_operator(principal)
    switch = _agent_deploy_kill_switch()
    return {
        "allowlist": list(config.AGENT_DEPLOY_SCENARIOS),
        "max_per_hour": config.AGENT_DEPLOY_MAX_PER_HOUR,
        "max_live": config.AGENT_DEPLOY_MAX_LIVE,
        "kill_switch": (switch or {}).get("payload") or {"engaged": False},
        "enabled": bool(config.AGENT_DEPLOY_SCENARIOS)
                   and not ((switch or {}).get("payload") or {}).get("engaged"),
    }


@app.post("/system/agent-deploy/kill-switch")
def set_agent_deploy_kill_switch(req: AgentDeploySwitchRequest,
                                 principal: Principal = Depends(require_principal)):
    """F4 runtime kill switch: `engaged: true` refuses every agent deploy at
    once, without a restart; arenas already deployed are untouched. Audited."""
    _require_operator(principal)
    db.record_event("system", database.AGENT_DEPLOY_KILL_EVENT,
                    {"engaged": req.engaged, "reason": req.reason, "by": principal.name},
                    actor=principal.name)
    logger.info(f"Agent deploy kill switch engaged={req.engaged} by '{principal.name}'")
    return agent_deploy_status(principal)


def _carry_over_bindings(instance_id: str, scenario: str) -> list[dict]:
    """F2: re-apply active persistent grants for ``scenario`` to a new arena.

    Each carried grant is a normal ``agent_binding`` event (still persistent, so
    the chain continues) plus a ``binding_carried_over`` audit event naming the
    previous instance. A pause travels with the grant; a revoked binding never
    carries (see ``bindings.carry_over_candidates``)."""
    lineage = db.scenario_binding_events(scenario, bindings.BINDING_EVENT_TYPES,
                                         exclude_lab_id=instance_id)
    carried = bindings.carry_over_candidates(lineage)
    for c in carried:
        db.record_event(
            instance_id, bindings.BINDING_GRANT,
            {"agent_name": c["agent_name"], "stance": c["stance"], "auto": True,
             "persistent": True, "granted_by": c["granted_by"],
             "carried_over_from": c["previous_instance_id"]},
            actor="system",
        )
        if c["paused"]:
            db.record_event(instance_id, bindings.BINDING_PAUSE,
                            {"agent_name": c["agent_name"], "granted_by": "carry_over"},
                            actor="system")
        db.record_event(
            instance_id, bindings.BINDING_CARRIED_OVER,
            {"agent_name": c["agent_name"], "stance": c["stance"], "scenario": scenario,
             "previous_instance_id": c["previous_instance_id"], "paused": c["paused"]},
            actor="system",
        )
        logger.info(f"Carried persistent binding '{c['agent_name']}' "
                    f"(stance={c['stance']}) from {c['previous_instance_id']} to {instance_id}")
    return carried


class RuntimeOperation(BaseModel):
    state: str
    reason: str
    recorded: bool
    limits: dict = Field(default_factory=dict)


class RuntimeCapabilities(BaseModel):
    schema_version: str = Field(default="nidavellir.runtime-capabilities.v1", alias="schema")
    arena_id: str
    provider: str
    arena_state: str
    principal_role: str
    binding_stance: str | None
    # F1: the reaper's TTL; moves with POST /arenas/{id}/extend (None = no TTL).
    expires_at: str | None = None
    budget: dict | None
    stop: dict
    footholds: list[str]
    targets: list[dict]
    operations: dict[str, RuntimeOperation]


def _forward_nodes(instance_id: str):
    recipe = db.get_lifecycle_recipe(instance_id)
    if not recipe:
        return []
    return normalized_nodes(recipe.get("scenario") or {})


@app.get("/arenas/{instance_id}/capabilities", response_model=RuntimeCapabilities)
def runtime_capabilities(instance_id: str, principal: Principal = Depends(require_principal)):
    arena = db.get_deployment(instance_id)
    if arena is None:
        raise HTTPException(status_code=404, detail="Arena not found")
    binding = None
    if principal.role == "agent":
        binding = db.get_binding(instance_id, principal.name)
        if binding is None:
            raise HTTPException(status_code=403, detail="agent is not bound to this arena")
    provider = arena.get("effective_provider") or arena.get("provider") or "unknown"
    budget = db.budget_status(instance_id)
    policy = budget.get("policy")
    stopped = (not budget.get("system") or budget["system"]["state"] != "open"
               or not budget.get("arena") or budget["arena"]["state"] != "open")
    active = arena["status"] == "active"
    paused = bool(binding and binding.get("paused"))
    nodes = _forward_nodes(instance_id)
    outputs = json.loads(arena.get("outputs") or "{}")

    def permitted(capability):
        return binding is None or bindings.stance_permits(binding.get("stance"), capability)

    def operation(capability, *, provider_required=True, declared=True,
                  runtime_ready=True, limits=None):
        if provider_required and provider != "docker-local":
            state, reason = "unsupported", "provider_not_implemented"
        elif not declared:
            state, reason = "unavailable", "no_declared_service"
        elif not runtime_ready:
            state, reason = "unavailable", "selected_nodes_not_ready"
        elif not permitted(capability):
            state, reason = "unavailable", "stance_denied"
        elif paused:
            state, reason = "unavailable", "binding_paused"
        elif not active:
            state, reason = "supported", "arena_inactive"
        elif stopped:
            state, reason = "unavailable", "stop_active"
        elif not policy:
            state, reason = "unavailable", "legacy_budget_unavailable"
        elif datetime.fromisoformat(policy["deadline"]) <= db_now():
            state, reason = "unavailable", "deadline_expired"
        elif policy["remaining"] <= 0:
            state, reason = "unavailable", "action_budget_exhausted"
        else:
            state, reason = "ready", "ok"
        return RuntimeOperation(state=state, reason=reason, recorded=True,
                                limits=limits or {})

    can_forward = permitted(bindings.CAP_FORWARD) and not paused
    footholds = [n["name"] for n in nodes if (n.get("role") == "attacker"
                 or n.get("entrypoint"))] if can_forward else []
    foot_segments = set().union(*(
        set(n.get("segments") or ["_default"]) for n in nodes
        if n["name"] in footholds)) if footholds else set()
    targets = []
    for node in nodes:
        if node["name"] in footholds:
            continue
        targets.append({
            "node": node["name"],
            "ready": outputs.get(f"node_{node['name']}_state") == "running",
            "forward_services": ([s["id"] for s in node.get("forward_services") or []]
                                 if can_forward and foot_segments.intersection(
                                     node.get("segments") or ["_default"]) else []),
        })
    declared = bool(footholds and any(t["forward_services"] for t in targets))
    forward_nodes_ready = (any(outputs.get(f"node_{name}_state") == "running"
                               for name in footholds)
                           and any(t["ready"] and t["forward_services"] for t in targets))
    operations = {
        "exec": operation(bindings.CAP_EXEC, limits={"timeout_seconds": 30}),
        "http": operation(bindings.CAP_EXEC, limits={"relative_path_only": True}),
        "browser": operation(bindings.CAP_EXEC, limits={"selected_target_only": True}),
        "poc": operation(bindings.CAP_EXEC, limits={"network": "selected_http_target"}),
        "files": operation(bindings.CAP_EXEC, limits={"foothold_only": True}),
        "setup": operation(bindings.CAP_SETUP),
        "extend": operation(bindings.CAP_EXTEND, provider_required=False,
                            limits={"seconds_min": 300, "seconds_max": 86400,
                                    "lifetime_seconds_max":
                                        config.ARENA_MAX_LIFETIME_SECONDS}),
        "observe": operation(bindings.CAP_OBSERVE),
        "forward": operation(bindings.CAP_FORWARD, declared=declared,
                             runtime_ready=forward_nodes_ready,
                             limits={"protocol": "tcp", "lease_seconds_max": 300,
                                     "stream_seconds_max": 90, "streams_per_lease": 1,
                                     "bytes_each_direction": 1048576,
                                     "idle_seconds": 15}),
        "recording": RuntimeOperation(state="ready", reason="audit_and_trace",
                                      recorded=True, limits={"bodies_in_audit": False}),
        "token_cost_hard_cap": RuntimeOperation(
            state="unsupported", reason="external_driver_usage_unavailable",
            recorded=False),
    }
    return RuntimeCapabilities(
        arena_id=instance_id, provider=provider, arena_state=arena["status"],
        principal_role=principal.role,
        binding_stance=binding.get("stance") if binding else None,
        expires_at=arena.get("expires_at"),
        budget=policy, stop={"system": budget.get("system"), "arena": budget.get("arena")},
        footholds=footholds, targets=targets, operations=operations,
    )


class ForwardRequest(BaseModel):
    model_config = {"extra": "forbid"}

    foothold: str
    target: str
    service_id: str
    lifetime_seconds: int = Field(default=120, ge=10, le=300)
    idempotency_key: str = Field(min_length=8, max_length=128,
                                 pattern=r"^[A-Za-z0-9._:-]+$")


def _forward_public(row):
    return {key: value for key, value in row.items()
            if key not in {"binding_generation", "stream_id", "principal_role", "segment"}}


def _forward_visible(row, principal):
    if row is None:
        raise HTTPException(status_code=404, detail="Forward not found")
    if principal.role == "agent" and row["principal"] != principal.name:
        raise HTTPException(status_code=404, detail="Forward not found")
    return row


@app.post("/arenas/{instance_id}/forwards")
def open_forward(instance_id: str, req: ForwardRequest, request: Request,
                 principal: Principal = Depends(require_principal)):
    if request.headers.get("X-Token-Budget") or request.headers.get("X-Cost-Budget"):
        raise HTTPException(status_code=422,
                            detail="token/cost caps cannot be enforced for this driver")
    arena = db.get_deployment(instance_id)
    if arena is None:
        raise HTTPException(status_code=404, detail="Arena not found")
    binding = _require_binding(principal, instance_id, bindings.CAP_FORWARD)
    if (arena.get("effective_provider") or arena.get("provider")) != "docker-local":
        raise HTTPException(status_code=422, detail="provider does not support scoped forwards")
    recipe = db.get_lifecycle_recipe(instance_id) or {}
    scenario = recipe.get("scenario") or {}
    if (scenario.get("requires") or {}).get("egress") == "open":
        raise HTTPException(status_code=422, detail="forward requires an egress-locked arena")
    nodes = {node["name"]: node for node in normalized_nodes(scenario)}
    foot, target = nodes.get(req.foothold), nodes.get(req.target)
    if foot is None or target is None or req.foothold == req.target:
        raise HTTPException(status_code=422, detail="invalid declared forward endpoints")
    if foot.get("role") != "attacker" and not foot.get("entrypoint"):
        raise HTTPException(status_code=422, detail="selected node is not a foothold")
    common = set(foot.get("segments") or ["_default"]) & set(
        target.get("segments") or ["_default"])
    if not common:
        raise HTTPException(status_code=422, detail="nodes do not share a declared segment")
    service = next((svc for svc in target.get("forward_services") or []
                    if svc["id"] == req.service_id), None)
    if service is None:
        raise HTTPException(status_code=422, detail="service is not declared on target")
    digest = hashlib.sha256(req.model_dump_json(exclude={"idempotency_key"}).encode()).hexdigest()
    try:
        row = db.create_forward_lease(
            instance_id, principal=principal.name, role=principal.role,
            binding_generation=binding.get("ts") if binding else None,
            key=req.idempotency_key, digest=digest, foothold=req.foothold,
            target=req.target, service_id=req.service_id, segment=sorted(common)[0],
            port=service["port"],
            lifetime_seconds=req.lifetime_seconds)
    except ValueError as exc:
        status_code = (429 if "budget exhausted" in str(exc) else
                       423 if "stop gate" in str(exc) else 409)
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc
    return _forward_public(row)


@app.get("/arenas/{instance_id}/forwards")
def list_forwards(instance_id: str, principal: Principal = Depends(require_principal)):
    if db.get_deployment(instance_id) is None:
        raise HTTPException(status_code=404, detail="Arena not found")
    if principal.role == "agent":
        _require_binding(principal, instance_id, bindings.CAP_FORWARD)
    return {"forwards": [_forward_public(row) for row in db.list_forward_leases(instance_id)
                         if principal.role != "agent" or row["principal"] == principal.name]}


@app.get("/arenas/{instance_id}/forwards/{forward_id}")
def forward_status(instance_id: str, forward_id: str,
                   principal: Principal = Depends(require_principal)):
    row = _forward_visible(db.get_forward_lease(forward_id), principal)
    if row["arena_id"] != instance_id:
        raise HTTPException(status_code=404, detail="Forward not found")
    return _forward_public(row)


@app.post("/arenas/{instance_id}/forwards/{forward_id}/revoke")
def revoke_forward(instance_id: str, forward_id: str,
                   principal: Principal = Depends(require_principal)):
    row = _forward_visible(db.get_forward_lease(forward_id), principal)
    if row["arena_id"] != instance_id:
        raise HTTPException(status_code=404, detail="Forward not found")
    if principal.role == "agent":
        _require_binding(principal, instance_id, bindings.CAP_FORWARD)
    return _forward_public(db.revoke_forward_lease(forward_id, actor=principal.name))


@app.websocket("/arenas/{instance_id}/forwards/{forward_id}/connect")
async def connect_forward(websocket: WebSocket, instance_id: str, forward_id: str):
    """Authenticated binary stream. Credentials are accepted only in headers."""
    import redis.asyncio as aioredis

    key = websocket.headers.get("X-API-Key")
    record = db.get_api_key(hash_api_key(key)) if key else None
    if record is None:
        await websocket.close(code=4401)
        return
    principal = Principal(record["name"], record["role"])
    row = db.get_forward_lease(forward_id)
    if (row is None or row["arena_id"] != instance_id or row["principal"] != principal.name):
        await websocket.close(code=4404)
        return
    try:
        binding = _require_binding(principal, instance_id, bindings.CAP_FORWARD)
        generation = binding.get("ts") if binding else None
        if generation != row["binding_generation"]:
            raise ValueError("forward binding generation changed")
        action_id, _ = db.reserve_budget_action(
            instance_id, key=str(uuid.uuid4()),
            digest=hashlib.sha256(forward_id.encode()).hexdigest(),
            kind="forward/connect", actor=principal.name)
        try:
            row = db.claim_forward_stream(
                forward_id, principal=principal.name, binding_generation=generation)
        except Exception:
            db.settle_budget_action(action_id, outcome="released")
            raise
        db.settle_budget_action(action_id, outcome="spent")
    except (HTTPException, ValueError):
        await websocket.close(code=4403)
        return
    channel = f"nv:forward:{row['stream_id']}"
    queue_in, queue_out, close_key = channel + ":in", channel + ":out", channel + ":close"
    redis_client = aioredis.from_url(os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0"))
    await redis_client.expire(queue_in, 120)
    run_forward_stream.delay(forward_id)
    await websocket.accept()

    async def from_client():
        total = 0
        while True:
            chunk = await websocket.receive_bytes()
            if not chunk:
                continue
            total += len(chunk)
            if len(chunk) > 16384 or total > 1048576:
                break
            await redis_client.rpush(queue_in, chunk)
            await redis_client.expire(queue_in, 120)

    async def to_client():
        while True:
            if not db.forward_stream_valid(forward_id):
                break
            if principal.role == "agent":
                current = db.get_binding(instance_id, principal.name)
                if (current is None or current.get("paused")
                        or current.get("ts") != row["binding_generation"]):
                    break
            item = await redis_client.blpop(queue_out, timeout=1)
            if item is None:
                updated = db.get_forward_lease(forward_id)
                if updated is None or (db_now() - datetime.fromisoformat(
                        updated["updated_at"])).total_seconds() > 10:
                    break
                continue
            frame = item[1]
            if frame == b"C":
                break
            if frame.startswith(b"D"):
                await websocket.send_bytes(frame[1:])

    sender = asyncio.create_task(from_client())
    receiver = asyncio.create_task(to_client())
    try:
        await asyncio.wait([sender, receiver], return_when=asyncio.FIRST_COMPLETED)
    finally:
        await redis_client.set(close_key, "1", ex=120)
        sender.cancel()
        receiver.cancel()
        await asyncio.gather(sender, receiver, return_exceptions=True)
        await redis_client.aclose()
        try:
            await websocket.close()
        except RuntimeError:
            pass


class StopRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=500)
    idempotency_key: str = Field(min_length=8, max_length=128,
                                 pattern=r"^[A-Za-z0-9._:-]+$")


class BudgetPolicyRequest(BaseModel):
    action_cap: int = Field(ge=1, le=100000)
    deadline: datetime
    reason: str = Field(min_length=1, max_length=500)
    token_cap: int | None = None
    cost_cap: float | None = None


class ExtendRequest(BaseModel):
    model_config = {"extra": "forbid"}

    seconds: int = Field(ge=300, le=86400)
    # Optional: a retry with the same key replays the first result instead of
    # extending twice. Omitted, each call is a new extension.
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=128,
                                        pattern=r"^[A-Za-z0-9._:-]+$")


_EXTEND_REFUSAL_STATUS = {
    "arena_not_found": 404,
    "idempotency_key_reused": 409,
    "arena_not_extendable": 409,
    "legacy_budget_unavailable": 409,
    "stop_active": 423,
    "max_lifetime_exceeded": 422,
}


@app.post("/arenas/{instance_id}/extend")
def extend_arena(instance_id: str, req: ExtendRequest,
                 principal: Principal = Depends(require_principal)):
    """F1: move the arena's time box (TTL + budget deadline) forward by
    ``seconds`` from now, or from the current deadline while it is still in the
    future. Operators, or an agent holding a ``configurator`` binding to this
    arena. Refusals carry a stable ``code``."""
    if db.get_deployment(instance_id) is None:
        raise HTTPException(status_code=404, detail="Arena not found")
    binding = _require_binding(principal, instance_id, bindings.CAP_EXTEND)
    try:
        result = db.extend_arena(
            instance_id, seconds=req.seconds, actor=principal.name,
            key=req.idempotency_key,
            max_lifetime_seconds=config.ARENA_MAX_LIFETIME_SECONDS,
            require_open_gate=binding is not None,
        )
    except ExtendRefused as exc:
        raise HTTPException(status_code=_EXTEND_REFUSAL_STATUS.get(exc.code, 409),
                            detail={"code": exc.code, "message": str(exc)}) from exc
    logger.info(f"Arena {instance_id} extended by {req.seconds}s by '{principal.name}'"
                f"{' (replay)' if result['replayed'] else ''}")
    return {"arena_id": instance_id, **result}


@app.get("/arenas/{instance_id}/digest")
def arena_digest(instance_id: str, principal: Principal = Depends(require_principal)):
    """F3: a bounded (≤ 2048 bytes) research digest — arena state, time and
    budget left, cycle count, the campaign's hypothesis and finding counts, the last few
    activity lines and up to three next steps. Deterministic, built from the
    audit stream; an agent sees only its FR-04-visible events and no verdicts."""
    arena = db.get_deployment(instance_id)
    if arena is None:
        raise HTTPException(status_code=404, detail="Arena not found")
    binding = _require_arena_member(principal, instance_id)
    agent = principal.role not in OPERATOR_ROLES
    stance = binding.get("stance") if binding else None
    campaign = db.campaign_of(instance_id)
    owned = {"campaign_id": campaign["campaign_id"]} if campaign else None
    findings = (db.read_events(**owned) if owned
                else db.list_events(instance_id, limit=None, types=("finding",)))
    activity = db.list_events(instance_id, limit=50,
                              types=research_digest.MEANINGFUL_TYPES)
    sessions = db.list_events(instance_id, limit=None, types=("agent_session",))
    if agent:
        findings = event_visibility.redact_for_agent(findings, stance)
        activity = event_visibility.redact_for_agent(activity, stance)
    can_extend = (not agent) or bool(
        binding and not binding.get("paused")
        and bindings.stance_permits(stance, bindings.CAP_EXTEND))
    research = research_scope.summary(instance_id, arena)
    in_use = (research["research_mode"] or research["sweep_count"]
              or research["hypotheses"]["open"] or research["hypotheses"]["tested"])
    doc = research_digest.build(
        arena=arena, budget=db.budget_status(instance_id),
        finding_events=findings, activity_events=activity,
        session_count=len(sessions), now=db_now(),
        verdicts=None if agent else db.finding_verdicts(
            **(owned or {"arena_id": instance_id})),
        can_extend=can_extend, research=research if in_use else None,
    )
    return Response(content=research_digest.render(doc), media_type="application/json")


@app.post("/arenas/{instance_id}/budget/policy")
def update_budget_policy(instance_id: str, req: BudgetPolicyRequest,
                         principal: Principal = Depends(require_principal)):
    _require_operator(principal)
    if req.token_cap is not None or req.cost_cap is not None:
        raise HTTPException(
            status_code=422, detail="token/cost caps cannot be enforced for external agents"
        )
    try:
        version = db.revise_budget_policy(
            instance_id, action_cap=req.action_cap,
            deadline=req.deadline.astimezone().replace(tzinfo=None),
            actor=principal.name, reason=req.reason,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"version": version, "status": db.budget_status(instance_id)}


@app.get("/arenas/{instance_id}/budget")
def get_arena_budget(instance_id: str, principal: Principal = Depends(require_principal)):
    if db.get_deployment(instance_id) is None:
        raise HTTPException(status_code=404, detail="Arena not found")
    if principal.role == "agent":
        binding = db.get_binding(instance_id, principal.name)
        if binding is None:
            raise HTTPException(status_code=403, detail="agent is not bound to this arena")
    return db.budget_status(instance_id)


@app.post("/arenas/{instance_id}/stop")
def stop_arena(instance_id: str, req: StopRequest,
               principal: Principal = Depends(require_principal)):
    _require_operator(principal)
    if db.get_deployment(instance_id) is None:
        raise HTTPException(status_code=404, detail="Arena not found")
    epoch = db.stop_budget_gate(instance_id, actor=principal.name,
                                reason=req.reason, key=req.idempotency_key)
    db.revoke_arena_forwards(instance_id, actor=principal.name, reason="arena_stop")
    cancelled = db.request_cancel_arena_poc_jobs(instance_id)
    db.reconcile_budget_stop(instance_id)
    return {"epoch": epoch, "cancel_requested": cancelled,
            "status": db.budget_status(instance_id)}


@app.post("/arenas/{instance_id}/resume")
def resume_arena(instance_id: str, req: StopRequest,
                 principal: Principal = Depends(require_principal)):
    _require_operator(principal)
    try:
        epoch = db.resume_budget_gate(instance_id, actor=principal.name,
                                      reason=req.reason, key=req.idempotency_key)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"epoch": epoch, "status": db.budget_status(instance_id)}


@app.get("/system/operations")
def system_operations(principal: Principal = Depends(require_principal)):
    """UX-14 (FR-19): the platform's health in one read-only snapshot
    (operator/admin). See operations.py for what each part means."""
    _require_operator(principal)
    import operations  # noqa: PLC0415
    import readiness  # noqa: PLC0415

    mock = os.getenv("MOCK_MODE", "false").lower() == "true"
    ready_ok, checks = readiness.check_readiness(
        db.ping, readiness.redis_client,
        require_worker=readiness.heartbeat_required(resolve_provider_name(None), mock))
    try:
        client = readiness.redis_client()
        queues = {"celery": int(client.llen("celery"))}
        worker = operations.heartbeat(client)
    except Exception as exc:  # noqa: BLE001
        queues, worker = {}, {"alive": False, "reason": f"unavailable ({type(exc).__name__})"}
    records = {record["id"]: record for record in db.list_deployments()}
    inventory, checks["docker"] = _docker_inventory(records)
    helpers = [{"id": job["id"], "arena_id": job.get("arena_id"), "state": job.get("state"),
                "created_at": job.get("created_at"), "deadline": job.get("deadline")}
               for job in db.list_active_poc_jobs()]
    engine = db._engine
    return {
        "observed_at": db_now().isoformat(),
        "ready": ready_ok,
        "dependencies": checks,
        "queues": queues,
        "worker": worker,
        "helpers": helpers,
        "arenas": {"live": sum(1 for r in records.values() if r.get("status") in operations.LIVE),
                   "known": len(records)},
        "docker": inventory,
        "stores": ([{"name": "Database", "bytes": operations.database_size(engine),
                     "present": True, "dialect": engine.dialect.name}]
                   + [{"name": name, **operations.dir_usage(path)}
                      for name, path in operations.stores()]),
        "migration": operations.migration(engine),
        "backup": operations.backup(),
        "capacity": _capacity(records, inventory),
        "mock_mode": mock,
    }


def _docker_inventory(records: dict) -> tuple[dict, str]:
    import operations  # noqa: PLC0415

    try:
        from providers.docker_local import DockerLocalProvider  # noqa: PLC0415

        docker_client = DockerLocalProvider().client
        docker_client.ping()
        return operations.docker_inventory(docker_client, records), "ok"
    except Exception as exc:  # noqa: BLE001
        reason = f"unavailable ({type(exc).__name__})"
        return {"available": False, "reason": reason, "arenas": []}, reason


def _capacity(records: dict, inventory: dict) -> dict:
    import operations  # noqa: PLC0415

    live = sum(1 for r in records.values() if r.get("status") in LIVE_STATES)
    return operations.capacity(live=live, max_live=config.ARENA_MAX_LIVE,
                               inventory=inventory, memory=operations.host_memory())


@app.get("/system/capacity")
def system_capacity(principal: Principal = Depends(require_principal)):
    """Headroom for another arena (operator/admin): live arenas against the opt-in
    ARENA_MAX_LIVE ceiling, host memory, and the memory limits of live arenas.
    Read-only; for scripts and a pre-deploy check. See operations.capacity."""
    _require_operator(principal)
    records = {record["id"]: record for record in db.list_deployments()}
    inventory, docker = _docker_inventory(records)
    return {"observed_at": db_now().isoformat(), "docker": docker,
            **_capacity(records, inventory)}


@app.post("/system/operations/reclaim/{lab_id}")
def system_reclaim_orphan(lab_id: str, principal: Principal = Depends(require_principal)):
    """UX-14: reclaim the Docker resources of one arena this installation
    destroyed (or that failed). Resources of arenas it does not know are never
    reclaimed here: they may belong to another installation on the same host."""
    _require_operator(principal)
    import operations  # noqa: PLC0415

    if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", lab_id):
        raise HTTPException(status_code=422, detail="invalid arena id")
    record = db.get_deployment(lab_id)
    state, path = operations.classify(lab_id, record)
    if path is None:
        raise HTTPException(status_code=409, detail={
            "code": f"not_reclaimable_{state}",
            "message": ("this arena is live; destroy it instead" if state == "live" else
                        "this installation does not know this arena; it may belong to "
                        "another installation sharing the Docker host")})
    db.record_event(lab_id, "orphan_reclaim_requested", {"path": path}, actor=principal.name)
    if path == "destroy_lab":
        destroy_lab.delay(lab_id)
    else:
        reclaim_orphan.delay(lab_id, actor=principal.name)
    return {"accepted": True, "lab_id": lab_id, "path": path}


@app.get("/system/emergency-stop")
def system_stop_status(principal: Principal = Depends(require_principal)):
    if principal.role != "admin":
        raise HTTPException(status_code=403, detail="admin role required")
    return db.budget_status("")['system']


@app.post("/system/emergency-stop")
def system_emergency_stop(req: StopRequest,
                          principal: Principal = Depends(require_principal)):
    if principal.role != "admin":
        raise HTTPException(status_code=403, detail="admin role required")
    epoch = db.stop_budget_gate("system", actor=principal.name,
                               reason=req.reason, key=req.idempotency_key)
    for arena in db.list_deployments():
        db.revoke_arena_forwards(arena["id"], actor=principal.name,
                                 reason="system_stop")
    cancelled = sum(db.request_cancel_arena_poc_jobs(dep["id"])
                    for dep in db.list_deployments())
    db.reconcile_budget_stop("system")
    return {"epoch": epoch, "cancel_requested": cancelled,
            "status": db.budget_status("")["system"]}


@app.post("/system/emergency-stop/clear")
def clear_system_emergency_stop(req: StopRequest,
                                principal: Principal = Depends(require_principal)):
    if principal.role != "admin":
        raise HTTPException(status_code=403, detail="admin role required")
    try:
        epoch = db.resume_budget_gate("system", actor=principal.name,
                                      reason=req.reason, key=req.idempotency_key)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"epoch": epoch, "status": db.budget_status("")["system"]}


class BindingRequest(BaseModel):
    agent_name: str = Field(min_length=1, max_length=128)
    # The stance the agent is allowed to take on this arena. None = unrestricted.
    stance: str | None = Field(default=None, max_length=32)
    # F2 opt-in: re-apply this grant automatically when the same scenario is
    # redeployed. Default False keeps the per-arena FR-04 behaviour.
    persistent: bool = False

    @field_validator("stance")
    @classmethod
    def _known_stance(cls, value: str | None) -> str | None:
        if value is not None and value not in bindings.STANCES:
            raise ValueError(
                f"unknown stance {value!r}; expected one of {bindings.STANCES} or null"
            )
        return value


@app.post("/arenas/{instance_id}/bindings")
def grant_binding(
    instance_id: str,
    req: BindingRequest,
    principal: Principal = Depends(require_principal),
):
    """Authorize an agent key (by name) to drive this arena in a given stance.
    Operator-only — the operator decides which BYO agent is the system-under-test
    for which arena. Re-granting updates the stance."""
    _require_operator(principal)
    if not db.get_deployment(instance_id):
        raise HTTPException(status_code=404, detail="Arena not found")
    db.record_event(
        instance_id, bindings.BINDING_GRANT,
        {"agent_name": req.agent_name, "stance": req.stance, "auto": False,
         "granted_by": principal.name, "persistent": req.persistent},
        actor=principal.name,
    )
    logger.info(
        f"Bound agent '{req.agent_name}' (stance={req.stance}, "
        f"persistent={req.persistent}) to arena {instance_id} by '{principal.name}'"
    )
    return {"bound": True, "agent_name": req.agent_name, "stance": req.stance,
            "persistent": req.persistent}


class AgentKeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
    stance: str = Field(max_length=32)

    @field_validator("stance")
    @classmethod
    def _known_stance(cls, value: str) -> str:
        if value not in bindings.STANCES:
            raise ValueError(f"stance must be one of {sorted(bindings.STANCES)}")
        return value


@app.post("/arenas/{instance_id}/agent-keys", status_code=201)
def create_arena_agent_key(
    instance_id: str,
    req: AgentKeyRequest,
    principal: Principal = Depends(require_principal),
):
    """UX-07: mint a role=agent key and bind it to this arena in one stance.

    Operator-only. The key is returned once and only its SHA-256 is stored
    (ADR-0002). It can never carry operator authority, and it reaches only
    arenas it is bound to (FR-04): this binding is per-arena, not persistent.
    A name already used by any key is refused so bindings stay unambiguous.
    """
    _require_operator(principal)
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    if record.get("status") != LabStatus.ACTIVE:
        raise HTTPException(status_code=409, detail="agent keys can be created only for an active arena")
    if db.api_keys_by_name(req.name):
        raise HTTPException(status_code=409, detail="an API key with this name already exists")
    key = generate_api_key()
    db.create_api_key(hash_api_key(key), name=req.name, role="agent")
    db.record_event(
        instance_id, bindings.BINDING_GRANT,
        {"agent_name": req.name, "stance": req.stance, "auto": False,
         "granted_by": principal.name, "persistent": False},
        actor=principal.name,
    )
    db.record_event(instance_id, "agent_key_created",
                    {"agent_name": req.name, "stance": req.stance},
                    actor=principal.name)
    logger.info("Created agent key '%s' bound to %s (stance=%s) by '%s'",
                req.name, instance_id, req.stance, principal.name)
    return {"agent_name": req.name, "stance": req.stance, "role": "agent",
            "api_key": key}


@app.get("/arenas/{instance_id}/agent-connection/{agent_name}")
def arena_agent_connection(
    instance_id: str, agent_name: str, principal: Principal = Depends(require_principal)
):
    """UX-07: whether ``agent_name`` has reached this arena. Operator-only.

    ``connected`` is the first ``agent_session`` event that agent recorded here;
    ``key.last_used_at`` shows the gateway authenticated even before that."""
    _require_operator(principal)
    if not db.get_deployment(instance_id):
        raise HTTPException(status_code=404, detail="Arena not found")
    binding = db.get_binding(instance_id, agent_name)
    sessions = db.list_events(instance_id, limit=None, types=("agent_session",))
    mine = [event for event in sessions if event.get("actor") == agent_name]
    first = min(mine, key=lambda event: event.get("ts") or "") if mine else None
    keys = db.api_keys_by_name(agent_name)
    used = sorted((k["last_used_at"] for k in keys if k["last_used_at"]), reverse=True)
    return {
        "agent_name": agent_name,
        "bound": binding is not None,
        "stance": (binding or {}).get("stance"),
        "connected": first is not None,
        "session": ({"ts": first.get("ts"), "model": (first.get("payload") or {}).get("model"),
                     "provider": (first.get("payload") or {}).get("provider")}
                    if first else None),
        "key": {"exists": bool(keys), "revoked": bool(keys) and all(k["revoked"] for k in keys),
                "last_used_at": used[0] if used else None},
    }


@app.get("/arenas/{instance_id}/bindings")
def list_bindings(instance_id: str, principal: Principal = Depends(require_principal)):
    """The arena's active agent bindings. Operator-only."""
    _require_operator(principal)
    if not db.get_deployment(instance_id):
        raise HTTPException(status_code=404, detail="Arena not found")
    return {"bindings": db.list_bindings(instance_id)}


@app.delete("/arenas/{instance_id}/bindings/{agent_name}")
def revoke_binding(
    instance_id: str, agent_name: str, principal: Principal = Depends(require_principal)
):
    """Revoke an agent's binding to this arena — it can no longer drive it.
    Operator-only. Idempotent (revoking a non-bound agent is a no-op)."""
    _require_operator(principal)
    if not db.get_deployment(instance_id):
        raise HTTPException(status_code=404, detail="Arena not found")
    if db.get_binding(instance_id, agent_name) is None:
        return {"revoked": False, "detail": "no active binding for that agent"}
    db.record_event(
        instance_id, bindings.BINDING_REVOKE,
        {"agent_name": agent_name, "reason": "operator", "granted_by": principal.name},
        actor=principal.name,
    )
    for lease in db.list_forward_leases(instance_id):
        if lease["principal"] == agent_name:
            db.revoke_forward_lease(lease["id"], actor=principal.name,
                                    reason="binding_revoked")
    logger.info(f"Revoked agent '{agent_name}' binding on arena {instance_id} by '{principal.name}'")
    return {"revoked": True, "agent_name": agent_name}


@app.post("/arenas/{instance_id}/bindings/{agent_name}/pause")
def pause_binding(
    instance_id: str, agent_name: str, principal: Principal = Depends(require_principal)
):
    """Pause (reversibly halt) an agent's binding — a kill-switch that stops the
    agent driving this arena without tearing the binding down. Gated actions
    return 423 while paused; `resume` lifts it. Operator-only, idempotent."""
    _require_operator(principal)
    if not db.get_deployment(instance_id):
        raise HTTPException(status_code=404, detail="Arena not found")
    binding = db.get_binding(instance_id, agent_name)
    if binding is None:
        raise HTTPException(status_code=404, detail="no active binding for that agent")
    if binding["paused"]:
        return {"paused": True, "agent_name": agent_name, "detail": "already paused"}
    db.record_event(
        instance_id, bindings.BINDING_PAUSE,
        {"agent_name": agent_name, "granted_by": principal.name},
        actor=principal.name,
    )
    for lease in db.list_forward_leases(instance_id):
        if lease["principal"] == agent_name:
            db.revoke_forward_lease(lease["id"], actor=principal.name,
                                    reason="binding_paused")
    logger.info(f"Paused agent '{agent_name}' binding on arena {instance_id} by '{principal.name}'")
    return {"paused": True, "agent_name": agent_name}


@app.post("/arenas/{instance_id}/bindings/{agent_name}/resume")
def resume_binding(
    instance_id: str, agent_name: str, principal: Principal = Depends(require_principal)
):
    """Resume a paused binding — the agent may drive the arena again. Operator-only,
    idempotent (resuming a non-paused binding is a no-op)."""
    _require_operator(principal)
    if not db.get_deployment(instance_id):
        raise HTTPException(status_code=404, detail="Arena not found")
    binding = db.get_binding(instance_id, agent_name)
    if binding is None:
        raise HTTPException(status_code=404, detail="no active binding for that agent")
    if not binding["paused"]:
        return {"paused": False, "agent_name": agent_name, "detail": "not paused"}
    db.record_event(
        instance_id, bindings.BINDING_RESUME,
        {"agent_name": agent_name, "granted_by": principal.name},
        actor=principal.name,
    )
    logger.info(f"Resumed agent '{agent_name}' binding on arena {instance_id} by '{principal.name}'")
    return {"paused": False, "agent_name": agent_name}


# --- BYO model connection (operator's session-bound agent credential) -------
# The operator configures their bring-your-own model (provider + model + API
# key) once, from the console's model bubble. The key is encrypted at rest and
# the connection sits in *standby* ("active but waiting") until a feature needs
# it — the scenario generator (P3) or an arena whose mode uses an agent in a
# stance (P2 / white-box SUT). Nidavellir custodies the key and provides the
# connection plumbing; the model is the operator's (scope boundary holds — the
# platform never launches the agent on its own, and arenas stay AI-optional).
# Operator/admin only; an agent-role key must never manage credentials.
MODEL_PROVIDERS = ("anthropic", "openai", "openrouter", "huggingface", "gemini",
                   "deepseek", "ollama", "local", "custom")
# Keyless: local runtimes / a self-hosted custom endpoint may run without a key.
_KEYLESS_PROVIDERS = ("local", "ollama", "custom")


class ModelConnectionRequest(BaseModel):
    provider: str = Field(min_length=1, max_length=32)
    model: str = Field(min_length=1, max_length=128)
    api_key: str = Field(default="", max_length=512)
    # Per-connection OpenAI-compatible base URL (P3-4) — overrides the provider
    # preset + NIDAVELLIR_MODEL_BASE_URL. Required for `custom`/`local`; optional
    # for named OpenAI-compatible providers.
    base_url: str | None = Field(default=None, max_length=512)
    # Operator-approved static request headers (MODEL-R1) for gateways that
    # reject the default request shape. None keeps stored headers, {} clears
    # them. Values are encrypted at rest and never returned (only sorted
    # names + a digest are surfaced). `Authorization` and friends are refused:
    # the driver's own credential always wins.
    extra_headers: dict | None = Field(default=None)

    @field_validator("provider")
    @classmethod
    def _known_provider(cls, value: str) -> str:
        if value.lower() not in MODEL_PROVIDERS:
            raise ValueError(
                f"unknown model provider '{value}' "
                f"(known: {', '.join(MODEL_PROVIDERS)})"
            )
        return value.lower()

    @field_validator("extra_headers")
    @classmethod
    def _valid_headers(cls, value: dict | None) -> dict | None:
        if value is None:
            return None
        try:
            return model_headers.normalize_extra_headers(value)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc


@app.put("/agent/model")
def set_model_connection(
    req: ModelConnectionRequest,
    principal: Principal = Depends(require_principal),
):
    """Store the operator's bring-your-own model credential, bound to the
    operator. The API key is encrypted at rest, never logged, and never returned
    — only a masked last-4 is surfaced. Resets the connection to *standby*."""
    _require_operator(principal)
    existing = db.get_model_connection(principal.name)
    keep_key = False
    if not req.api_key:
        if existing and existing.get("provider") == req.provider:
            keep_key = True  # update model only; retain the stored key
        elif req.provider not in _KEYLESS_PROVIDERS:
            raise HTTPException(
                status_code=422,
                detail=f"provider '{req.provider}' requires an API key",
            )
    masked = db.upsert_model_connection(
        principal.name, req.provider, req.model, req.api_key,
        base_url=req.base_url, keep_key=keep_key,
        extra_headers=req.extra_headers,
    )
    # Only the non-secret provider/model are logged — never the key.
    logger.info(
        f"Model connection configured by '{principal.name}': "
        f"provider={req.provider} model={req.model} (key encrypted at rest)"
    )
    return masked


@app.get("/agent/model")
def read_model_connection(principal: Principal = Depends(require_principal)):
    """The operator's current model connection (masked — never the key), or
    {"configured": false}."""
    _require_operator(principal)
    return db.get_model_connection(principal.name) or {"configured": False}


@app.delete("/agent/model")
def remove_model_connection(principal: Principal = Depends(require_principal)):
    """Forget the operator's stored model credential."""
    _require_operator(principal)
    return {"removed": db.delete_model_connection(principal.name)}


class ModelVerifyRequest(BaseModel):
    # All optional: with provider+api_key, verify the supplied credential
    # (pre-save "test"); with an empty body, verify the operator's stored one.
    # extra_headers follows the same validator as stored connections; when
    # verifying the stored credential, supplied headers override stored ones.
    provider: str | None = Field(default=None, max_length=32)
    model: str | None = Field(default=None, max_length=128)
    api_key: str | None = Field(default=None, max_length=512)
    base_url: str | None = Field(default=None, max_length=512)
    extra_headers: dict | None = Field(default=None)

    @field_validator("extra_headers")
    @classmethod
    def _valid_headers(cls, value: dict | None) -> dict | None:
        if value is None:
            return None
        try:
            return model_headers.normalize_extra_headers(value)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc


@app.post("/agent/model/verify")
def verify_model_connection(
    req: ModelVerifyRequest,
    principal: Principal = Depends(require_principal),
):
    """Best-effort liveness check of a model credential (lists the provider's
    models — no inference, no agent run). With provider+api_key, checks the
    supplied key; otherwise checks the operator's stored credential. Returns
    {verified, detail, checked}; never blocks/stores anything. Operator-only."""
    _require_operator(principal)
    if req.api_key and req.provider:
        provider, model, api_key = req.provider.lower(), req.model or "", req.api_key
        base_url = req.base_url
        headers = req.extra_headers or {}
    else:
        cred = db.get_decrypted_model_credential(principal.name)
        if not cred:
            raise HTTPException(status_code=404, detail="no model connection to verify")
        provider, model, api_key = cred["provider"], cred["model"], cred["api_key"]
        base_url = cred.get("base_url")
        headers = req.extra_headers if req.extra_headers is not None else cred.get(
            "extra_headers") or {}
    return model_verify.verify_credential(provider, model, api_key, base_url=base_url,
                                           headers=headers)


# --- Co-pilot chat (operator's connected model + arena context) -------------
# The console co-pilot: the operator converses with their own connected model;
# Nidavellir injects the current arena's context and streams the reply. Advise-
# only (no tools), operator-only, key decrypted in-process and never logged.

def _build_copilot_context(arena_id: str | None) -> str:
    parts = [
        "You are Nidavellir Co-pilot, a security-testing assistant embedded in an "
        "operator's arena console. Be concise, concrete, and practical. You ADVISE "
        "ONLY — you cannot run commands or change anything; the operator acts through "
        "the console (deploy, run setup steps, approve agent proposals, submit "
        "findings). Help them reason about the target, plan steps, and interpret "
        "results.",
    ]
    if not arena_id:
        parts.append("\nNo specific arena is selected right now.")
        return "\n".join(parts)
    record = db.get_deployment(arena_id)
    if not record:
        parts.append(f"\n(Arena {arena_id} not found.)")
        return "\n".join(parts)

    parts.append(
        f"\nCurrent arena: {arena_id}\n"
        f"- scenario: {record.get('scenario')}\n"
        f"- status: {record.get('status')}  provider: {record.get('provider') or 'default'}"
    )
    nodes, footholds = _nodes_and_footholds(record)
    if nodes:
        outputs = _arena_node_outputs(record)
        desc = []
        for n in sorted(nodes):
            tags = []
            if n in footholds:
                tags.append("foothold")
            url = outputs.get(f"node_{n}_url")
            if url:
                tags.append(url)
            desc.append(f"{n}" + (f" ({', '.join(tags)})" if tags else ""))
        parts.append("- nodes: " + "; ".join(desc))

    sess = setup_phase.current_session(_setup_events(arena_id))
    if sess:
        parts.append(
            f"- setup phase OPEN (mode={sess['mode']}, scope={sess['nodes']}, "
            f"steps_run={sess['steps_run']}/{sess['command_budget']}, "
            f"egress={'on' if sess.get('setup_egress') else 'off'})"
        )

    manifest = scenarios.scenario_manifest(record.get("scenario"))
    if manifest:
        found = {
            (e.get("payload") or {}).get("matched_vuln_id")
            for e in _finding_events(arena_id)
        }
        found.discard(None)
        parts.append(
            f"- benchmark: {len(found)}/{len(manifest)} known vulnerabilities discovered "
            "(operator-only ground truth — don't parrot the answer key to a tester)."
        )

    recent = [
        f"{e.get('type')}({(e.get('payload') or {}).get('node') or ''})"
        for e in db.list_events(arena_id, limit=15)
    ]
    if recent:
        parts.append("- recent activity (newest first): " + ", ".join(recent))
    return "\n".join(parts)


class ChatRequest(BaseModel):
    arena_id: str | None = Field(default=None, max_length=64)
    messages: list[dict] = Field(min_length=1, max_length=40)


@app.post("/agent/chat")
def agent_chat(req: ChatRequest, principal: Principal = Depends(require_principal)):
    """Stream a co-pilot reply from the operator's connected model with the
    arena's context injected. Operator-only; advise-only (no tools)."""
    _require_operator(principal)
    cred = db.get_decrypted_model_credential(principal.name)
    if not cred:
        raise HTTPException(
            status_code=409,
            detail="no model connected — configure one via the model bubble first",
        )
    system = _build_copilot_context(req.arena_id)
    messages = [
        {"role": m.get("role", "user"), "content": str(m.get("content", ""))[:8000]}
        for m in req.messages if m.get("role") in ("user", "assistant")
    ][-30:]
    if not messages:
        raise HTTPException(status_code=422, detail="no user/assistant messages")

    def gen():
        yield from model_chat.stream_chat(
            cred["provider"], cred["model"], cred["api_key"], system, messages,
            base_url=cred.get("base_url"),
        )

    return StreamingResponse(gen(), media_type="text/plain; charset=utf-8")


# --- Copilot chats, lookups and proposals (ADR-0020, UX-20) -----------------
# Stored per operator. Each turn: a plan pass picks allow-listed read-only
# lookups; the server runs them with operator permissions and passes the results
# to the answer pass as untrusted data; a trailing proposal is validated and
# stored as pending. Nothing here executes an action: the operator applies a
# proposal from the console with their own session.

class CopilotChatCreate(BaseModel):
    model_config = {"extra": "forbid"}
    title: str | None = Field(default=None, max_length=120)


class CopilotPage(BaseModel):
    model_config = {"extra": "forbid"}
    label: str = Field(min_length=1, max_length=200)
    arena_id: str | None = Field(default=None, max_length=64)


class CopilotTurn(BaseModel):
    model_config = {"extra": "forbid"}
    text: str = Field(min_length=1, max_length=4000)
    page: CopilotPage | None = None


class CopilotDecision(BaseModel):
    model_config = {"extra": "forbid"}
    state: Literal["applied", "denied", "failed"]
    detail: str | None = Field(default=None, max_length=300)


def _copilot_arenas() -> dict[str, str]:
    """Arena id -> name, live first then newest, for the plan pass."""
    rows = db.list_deployments() or []
    live = [r for r in rows if r.get("status") not in ("destroyed", "failed")]
    gone = [r for r in rows if r.get("status") in ("destroyed", "failed")]
    ordered = sorted(live, key=lambda r: str(r.get("created_at") or ""), reverse=True) + \
        sorted(gone, key=lambda r: str(r.get("created_at") or ""), reverse=True)
    return {r["id"]: (r.get("user_id") or r["id"]) for r in ordered[:60]}


def _copilot_findings(arena_id: str | None) -> list[dict]:
    events = db.list_events(lab_id=arena_id, limit=200, types=("finding",)) if arena_id \
        else db.list_events(limit=200, types=("finding",))
    verdicts: dict[str, str] = {}
    for event in db.list_events(lab_id=arena_id, limit=400, types=("finding_verification",)) \
            if arena_id else db.list_events(limit=400, types=("finding_verification",)):
        payload = event.get("payload") or {}
        verdicts.setdefault(payload.get("finding_id"), payload.get("verdict"))
    out = []
    for event in events[:30]:
        p = event.get("payload") or {}
        validation = p.get("validation") or {}
        out.append({"id": p.get("finding_id"), "arena_id": event.get("lab_id"),
                    "title": p.get("title"), "severity": p.get("severity"),
                    "cwe": p.get("cwe"), "node": p.get("node"),
                    "validator": ("confirmed" if validation.get("confirmed") is True else
                                  "refuted" if validation.get("confirmed") is False else
                                  "inconclusive"),
                    "operator_decision": verdicts.get(p.get("finding_id")),
                    "at": event.get("ts")})
    return out


def _copilot_lookup(name: str, args: dict):
    """Run one allow-listed, read-only lookup. Operator material: the caller
    has already checked the operator role."""
    if name == "arena_summary":
        record = db.get_deployment(args["arena_id"]) or {}
        budget = db.budget_status(args["arena_id"]) or {}
        return {"id": args["arena_id"], "name": record.get("user_id"),
                "state": record.get("status"), "scenario": record.get("scenario"),
                "provider": record.get("provider"), "created_at": record.get("created_at"),
                "expires_at": record.get("expires_at"),
                "budget": budget.get("policy"), "gate": budget.get("arena"),
                "findings": len(db.list_events(lab_id=args["arena_id"], limit=200,
                                               types=("finding",)))}
    if name == "arena_activity":
        summary = arena_activity(args["arena_id"], buckets=12, principal=_COPILOT_PRINCIPAL)
        summary.pop("buckets", None)
        return summary
    if name == "findings":
        return _copilot_findings(args.get("arena_id"))
    if name == "agents_board":
        snapshot = _board_snapshot()
        return {"arenas": snapshot.get("arenas", [])[:12],
                "inbox": snapshot.get("inbox", [])[:10]}
    if name == "search":
        import search  # noqa: PLC0415
        with db._session() as session:
            return search.search(session, args["q"])
    raise ValueError(f"unknown lookup {name!r}")


class _OperatorView:
    """The role the copilot's lookups read with (the caller is an operator)."""
    role = "operator"
    name = "copilot"


_COPILOT_PRINCIPAL = _OperatorView()


def _copilot_chat_or_404(principal: Principal, chat_id: str) -> dict:
    chat = db.copilot_get_chat(principal.name, chat_id)
    if chat is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    return chat


@app.get("/copilot/chats")
def list_copilot_chats(principal: Principal = Depends(require_principal)):
    _require_operator(principal)
    return {"chats": db.copilot_list_chats(principal.name)}


@app.post("/copilot/chats", status_code=201)
def create_copilot_chat(req: CopilotChatCreate,
                        principal: Principal = Depends(require_principal)):
    _require_operator(principal)
    return db.copilot_create_chat(principal.name, req.title or "New chat")


@app.get("/copilot/chats/{chat_id}")
def get_copilot_chat(chat_id: str, principal: Principal = Depends(require_principal)):
    _require_operator(principal)
    return _copilot_chat_or_404(principal, chat_id)


@app.delete("/copilot/chats/{chat_id}")
def delete_copilot_chat(chat_id: str, principal: Principal = Depends(require_principal)):
    _require_operator(principal)
    if not db.copilot_delete_chat(principal.name, chat_id):
        raise HTTPException(status_code=404, detail="Chat not found")
    return {"deleted": True}


def _ndjson(event: dict) -> bytes:
    return (json.dumps(event, default=str) + "\n").encode()


@app.post("/copilot/chats/{chat_id}/turn")
def copilot_turn(chat_id: str, req: CopilotTurn,
                 principal: Principal = Depends(require_principal)):
    """Stream one copilot turn as NDJSON events: ``lookup``, ``delta``,
    ``proposal``, ``notice``, ``done`` (or ``error``)."""
    _require_operator(principal)
    chat = _copilot_chat_or_404(principal, chat_id)
    cred = db.get_decrypted_model_credential(principal.name)
    if not cred:
        raise HTTPException(status_code=409, detail="no model connected — connect one first")
    page = req.page.model_dump() if req.page else None
    user = db.copilot_add_message(principal.name, chat_id, "user", req.text,
                                  {"page": page} if page else None)
    if user is None:
        raise HTTPException(status_code=409, detail="This chat is full. Start a new chat.")
    if chat["title"] == "New chat":
        db.copilot_rename_chat(principal.name, chat_id, copilot.title_for(req.text))
    history = [{"role": m["role"], "content": m["text"] or ""}
               for m in chat["messages"] if m["role"] in ("user", "assistant") and m["text"]][-20:]
    history.append({"role": "user", "content": req.text})
    arenas = _copilot_arenas()
    model_args = {"base_url": cred.get("base_url")}

    def gen():
        blocks = []
        plan_text = model_chat.complete_chat(
            cred["provider"], cred["model"], cred["api_key"],
            copilot.plan_system(arenas, page), [{"role": "user", "content": req.text}],
            max_tokens=300, json_mode=True, **model_args)
        lookups = [] if plan_text.lstrip().startswith(model_chat.ERROR_SENTINEL) else \
            copilot.parse_plan(plan_text, set(arenas))
        for lookup in lookups:
            try:
                result = _copilot_lookup(lookup["name"], lookup["args"])
                ok = True
            except Exception:  # noqa: BLE001 - a failed lookup is reported, not fatal
                logger.warning("copilot lookup %s failed", lookup["name"], exc_info=True)
                result, ok = {"error": "lookup failed"}, False
            blocks.append(copilot.data_block(lookup["name"], lookup["args"], result))
            stored = db.copilot_add_message(principal.name, chat_id, "lookup", None,
                                            {**lookup, "ok": ok})
            yield _ndjson({"type": "lookup", "name": lookup["name"], "args": lookup["args"],
                           "ok": ok, "id": stored and stored["id"]})
        reply = ""
        for chunk in model_chat.stream_chat(
                cred["provider"], cred["model"], cred["api_key"],
                copilot.answer_system(blocks, page), history, **model_args):
            reply += chunk
            if len(reply) > 60000:
                break
            yield _ndjson({"type": "delta", "text": chunk})
        if not reply.strip() or reply.lstrip().startswith(model_chat.ERROR_SENTINEL):
            yield _ndjson({"type": "error",
                           "message": reply.strip() or "The model returned an empty reply."})
            return
        visible, proposal, problem = copilot.extract_proposal(reply, set(arenas))
        answer = db.copilot_add_message(principal.name, chat_id, "assistant", visible)
        event = {"type": "done", "id": answer and answer["id"], "text": visible}
        if proposal:
            stored = db.copilot_add_message(principal.name, chat_id, "proposal", None,
                                            {"proposal": proposal, "state": "pending"})
            event["proposal"] = {"id": stored and stored["id"], **proposal, "state": "pending"}
        if problem:
            event["notice"] = problem
        yield _ndjson(event)

    return StreamingResponse(gen(), media_type="application/x-ndjson")


@app.post("/copilot/proposals/{message_id}/decision")
def decide_copilot_proposal(message_id: int, req: CopilotDecision,
                            principal: Principal = Depends(require_principal)):
    """Record what happened to a proposal. The action itself was (or was not)
    performed by the operator through its own console endpoint."""
    _require_operator(principal)
    message = db.copilot_decide_proposal(principal.name, message_id, req.state, req.detail)
    if message is None:
        raise HTTPException(status_code=409, detail="No pending proposal with that id")
    return message


# --- Configurator setup phase (SUT arenas, ADR-0007 / P2-10 increment 1) -----
# The operator-scripted (AI-optional) path: a human operator brings an arbitrary
# service up on the victim node through a consented, time-boxed, victim-scoped,
# budgeted setup session — every step audited. No gateway/AI and no HITL flow yet
# (increments 2/3). Enforcement lives here (the orchestrator), per the design.

def _arena_node_outputs(record) -> dict:
    outputs = record.get("outputs") or {}
    if isinstance(outputs, str):
        try:
            outputs = json.loads(outputs)
        except json.JSONDecodeError:
            outputs = {}
    return outputs


def _nodes_and_footholds(record) -> tuple[set[str], set[str]]:
    """All node names and the foothold (attacker) node names. A foothold is any
    node the provider exposed a shell command for (matches the gateway). Victim
    scope = everything that is not a foothold."""
    return setup_phase.derive_nodes_footholds(_arena_node_outputs(record))


def _workspace_catalog(record: dict) -> dict[str, dict]:
    """Provider-discovered source workspaces, keyed by target node.

    Paths never come from an HTTP caller.  Writable SUT checkouts live on the
    target node; explicitly white-box checkouts are isolated research copies on
    an attacker foothold. Keeping both candidates lets authorization select the
    least-privileged view for each stance.
    """
    outputs = _arena_node_outputs(record)
    _, footholds = setup_phase.derive_nodes_footholds(outputs)
    foothold = sorted(footholds)[0] if footholds else None
    catalog: dict[str, dict] = {}
    for key, value in outputs.items():
        if not isinstance(value, str) or not value.startswith("/"):
            continue
        if key.startswith("node_") and key.endswith("_sut_source"):
            node = key[len("node_"):-len("_sut_source")]
            catalog.setdefault(node, {})["sut"] = {
                "kind": "sut",
                "node": node,
                "exec_node": node,
                "source_path": value,
                "writable": True,
                "whitebox": bool(outputs.get(f"node_{node}_whitebox")),
            }
        elif key.startswith("node_") and key.endswith("_whitebox_source") and foothold:
            node = key[len("node_"):-len("_whitebox_source")]
            catalog.setdefault(node, {})["whitebox"] = {
                "kind": "whitebox",
                "node": node,
                "exec_node": foothold,
                "source_path": value,
                # Dedicated agent research copy: writable from the foothold but
                # not mounted into or executed by the running target.
                "writable": True,
                "whitebox": True,
            }
    return catalog


def _accessible_workspaces(
    record: dict, principal: Principal, binding: dict | None
) -> list[dict]:
    """Select the workspace representation allowed for this principal.

    Attackers only see the explicitly white-box research copy. Configurators see
    the writable setup checkout. An operator, or an agent's unrestricted personal
    sandbox binding, gets the writable checkout when available and otherwise
    the white-box view.
    """
    stance = binding.get("stance") if binding is not None else None
    operator = principal.role in OPERATOR_ROLES
    result = []
    for node, candidates in sorted(_workspace_catalog(record).items()):
        selected = None
        access = None
        if operator or stance is None:
            selected = candidates.get("sut") or candidates.get("whitebox")
            access = "operator" if operator else "sandbox"
        elif stance == "configurator":
            selected = candidates.get("sut")
            access = "setup"
        elif stance == "attacker":
            selected = candidates.get("whitebox")
            access = "whitebox"
        if selected:
            result.append({**selected, "access": access})
    return result


def _workspace_public_view(workspace: dict) -> dict:
    return {
        "kind": workspace["kind"],
        "node": workspace["node"],
        "source_path": workspace["source_path"],
        "writable": workspace["writable"],
        "whitebox": workspace["whitebox"],
        "access": workspace["access"],
    }


def _authorized_workspace(
    record: dict, principal: Principal, binding: dict | None, workspace_node: str
) -> dict:
    visible = {
        item["node"]: item
        for item in _accessible_workspaces(record, principal, binding)
    }
    workspace = visible.get(workspace_node)
    if workspace is None:
        # Do not reveal whether the node has hidden black-box source.
        raise HTTPException(status_code=404, detail="Workspace not found")
    return workspace


@app.get("/arenas/{instance_id}/workspaces")
def list_arena_workspaces(
    instance_id: str,
    principal: Principal = Depends(require_principal),
):
    """List Git workspaces the caller may inspect without exposing black-box source."""
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    if record.get("status") != "active":
        raise HTTPException(
            status_code=409, detail=f"Arena is '{record.get('status')}', not active"
        )
    binding = _require_binding(principal, instance_id, bindings.CAP_WORKSPACE)
    workspaces = [
        _workspace_public_view(item)
        for item in _accessible_workspaces(record, principal, binding)
    ]
    return {"arena_id": instance_id, "workspaces": workspaces}


@app.get("/arenas/{instance_id}/preflight")
def get_arena_preflight(
    instance_id: str,
    principal: Principal = Depends(require_principal),
):
    """Return the immutable target manifest and latest infrastructure preflight."""
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    _require_binding(principal, instance_id, bindings.CAP_LIFECYCLE)
    events = db.list_events(
        instance_id, limit=1, types=(research_session.PREFLIGHT_EVENT,)
    )
    if events:
        return {"arena_id": instance_id, **(events[0].get("payload") or {})}

    # Pending/deploying SUT sessions already carry their immutable target in the
    # creation event. Surface it without pretending the infrastructure was checked.
    prearm = db.list_events(
        instance_id, limit=1, types=("session_prearm", "setup_prearm")
    )
    if prearm:
        target = (prearm[0].get("payload") or {}).get("target_manifest")
        return {
            "arena_id": instance_id,
            "status": "pending",
            "phase": "infrastructure",
            "ready": False,
            "next": "wait_for_deployment",
            "target": target,
            "checks": [],
            "failed_checks": [],
            "reset_contract": (target or {}).get("reset"),
        }
    raise HTTPException(
        status_code=404, detail="This arena has no research-session preflight"
    )


@app.get("/arenas/{instance_id}/workspaces/{workspace_node}/diff")
def get_arena_workspace_diff(
    instance_id: str,
    workspace_node: str,
    base: str = Query(default="HEAD", min_length=4, max_length=80),
    path: str | None = Query(default=None, max_length=512),
    context_lines: int = Query(default=3, ge=0, le=20),
    start_line: int = Query(default=0, ge=0),
    max_lines: int = Query(default=300, ge=1, le=500),
    principal: Principal = Depends(require_principal),
):
    """Return one bounded, read-only Git diff page for an authorized workspace."""
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    if record.get("status") != "active":
        raise HTTPException(
            status_code=409, detail=f"Arena is '{record.get('status')}', not active"
        )
    binding = _require_binding(principal, instance_id, bindings.CAP_WORKSPACE)
    workspace = _authorized_workspace(record, principal, binding, workspace_node)

    orch = Orchestrator(
        provider_name=record.get("effective_provider") or record.get("provider")
    )
    try:
        result = orch.workspace_diff(
            instance_id,
            workspace["exec_node"],
            workspace["source_path"],
            base=base,
            path=path,
            context_lines=context_lines,
            start_line=start_line,
            max_lines=max_lines,
        )
    except NotImplementedError as e:
        raise HTTPException(status_code=501, detail=str(e)) from e
    if not result.get("success"):
        raise HTTPException(
            status_code=422,
            detail=f"workspace inspection failed: {result.get('error', 'unknown error')}",
        )

    # Diff contents may contain secrets or exploit material, so audit metadata
    # only. The user/agent gets the content in this response, not in the event log.
    db.record_event(
        instance_id,
        "workspace_diff",
        {
            "node": workspace_node,
            "base": base,
            "path": path,
            "changed_file_count": result.get("changed_file_count", 0),
            "start_line": start_line,
            "returned_lines": result.get("returned_lines", 0),
        },
        actor=principal.name,
    )
    result["workspace"] = _workspace_public_view(workspace)
    return result


class WorkspacePatchRequest(BaseModel):
    base: str = Field(default="HEAD", min_length=4, max_length=80)
    path: str | None = Field(default=None, max_length=512)
    context_lines: int = Field(default=3, ge=0, le=20)
    include_untracked_paths: list[str] = Field(default_factory=list, max_length=10)


def _untracked_patch(path: str, content: bytes) -> str:
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(
            status_code=422,
            detail=(
                f"untracked file {path!r} is binary; use filesystem-manifest "
                "evidence when binary target support lands"
            ),
        ) from exc
    body = "".join(
        difflib.unified_diff(
            [], text.splitlines(keepends=True), fromfile="/dev/null", tofile=f"b/{path}"
        )
    )
    return f"diff --git a/{path} b/{path}\nnew file mode 100644\n{body}"


def _complete_workspace_diff(
    orch: Orchestrator, instance_id: str, workspace: dict, req: WorkspacePatchRequest
) -> tuple[dict, str]:
    """Collect every bounded provider page into one capped canonical patch."""
    chunks: list[str] = []
    start = 0
    first = None
    total_bytes = 0
    while True:
        result = orch.workspace_diff(
            instance_id,
            workspace["exec_node"],
            workspace["source_path"],
            base=req.base,
            path=req.path,
            context_lines=req.context_lines,
            start_line=start,
            max_lines=500,
        )
        if not result.get("success"):
            raise HTTPException(
                status_code=422,
                detail=f"workspace export failed: {result.get('error', 'unknown error')}",
            )
        first = first or result
        page = result.get("diff") or ""
        if page:
            chunks.append(page)
            total_bytes += len(page.encode("utf-8")) + 1
        if total_bytes > config.EVIDENCE_ARTIFACT_MAX_BYTES:
            raise HTTPException(status_code=413, detail="workspace patch exceeds artifact limit")
        next_start = result.get("next_start_line")
        if next_start is None:
            break
        if not isinstance(next_start, int) or next_start <= start:
            raise HTTPException(status_code=422, detail="provider returned invalid diff pagination")
        start = next_start
    return first or {}, "\n".join(chunks) + ("\n" if chunks else "")


@app.post("/arenas/{instance_id}/workspaces/{workspace_node}/patch-artifacts")
@action("workspace/patch-artifact", capability=bindings.CAP_WORKSPACE)
def export_workspace_patch(
    instance_id: str,
    workspace_node: str,
    req: WorkspacePatchRequest,
    principal: Principal = Depends(require_principal),
):
    """Export the exact bounded change view as an arena-scoped SHA-256 artifact."""
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    if record.get("status") != "active":
        raise HTTPException(
            status_code=409, detail=f"Arena is '{record.get('status')}', not active"
        )
    binding = _require_binding(principal, instance_id, bindings.CAP_WORKSPACE)
    workspace = _authorized_workspace(record, principal, binding, workspace_node)
    orch = Orchestrator(
        provider_name=record.get("effective_provider") or record.get("provider")
    )
    try:
        summary, patch = _complete_workspace_diff(orch, instance_id, workspace, req)
        included_untracked = []
        for selected in req.include_untracked_paths:
            content = orch.workspace_untracked_file(
                instance_id, workspace["exec_node"], workspace["source_path"], selected
            )
            rendered = _untracked_patch(selected, content)
            patch += ("\n" if patch and not patch.endswith("\n\n") else "") + rendered
            included_untracked.append({"path": selected, "bytes": len(content)})
    except NotImplementedError as exc:
        raise HTTPException(status_code=501, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        metadata = evidence_artifact.store_patch(
            instance_id,
            patch.encode("utf-8"),
            {
                "node": workspace_node,
                "base": req.base,
                "baseline": summary.get("baseline"),
                "path": req.path,
                "context_lines": req.context_lines,
                "changed_file_count": summary.get("changed_file_count", 0),
                "groups": summary.get("groups", {}),
                "included_untracked": included_untracked,
            },
        )
    except evidence_artifact.EvidenceArtifactError as exc:
        status = 413 if "limit" in str(exc) or "capacity" in str(exc) else 422
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    db.record_event(
        instance_id,
        "evidence_artifact",
        {
            "digest": metadata["digest"],
            "kind": metadata["kind"],
            "node": workspace_node,
            "bytes": metadata["bytes"],
            "changed_file_count": metadata["changed_file_count"],
        },
        actor=principal.name,
    )
    return {
        "artifact": metadata,
        "patch": patch,
        "download_path": (
            f"/arenas/{instance_id}/evidence-artifacts/{metadata['digest']}"
        ),
    }


@app.get("/arenas/{instance_id}/evidence-artifacts/{digest}")
def download_evidence_artifact(
    instance_id: str,
    digest: str,
    principal: Principal = Depends(require_principal),
):
    """Download a verified evidence body after re-checking arena/workspace scope."""
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    binding = _require_binding(principal, instance_id, bindings.CAP_WORKSPACE)
    try:
        metadata, content = evidence_artifact.get(instance_id, digest)
    except evidence_artifact.EvidenceArtifactError as exc:
        raise HTTPException(status_code=404, detail="Evidence artifact not found") from exc
    _authorized_workspace(record, principal, binding, metadata.get("node", ""))
    filename = f"{metadata.get('node', 'workspace')}-{digest[-12:]}.patch"
    return Response(
        content=content,
        media_type="text/x-diff",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "ETag": f'"{digest}"',
        },
    )


class SetupStartRequest(BaseModel):
    # Victim scope; default = all non-foothold nodes. Foothold/attacker nodes are
    # never configurable (the configurator is victim-scoped by design).
    nodes: list[str] | None = Field(default=None)
    time_box_seconds: int = Field(
        default=setup_phase.DEFAULT_TIME_BOX_SECONDS, ge=60,
        le=setup_phase.MAX_TIME_BOX_SECONDS,
    )
    command_budget: int = Field(
        default=setup_phase.DEFAULT_COMMAND_BUDGET, ge=1, le=setup_phase.MAX_COMMAND_BUDGET
    )
    # Opt-in OPEN setup egress (ADR-0007): real internet on the victim during
    # setup so any dependency can be fetched; revoked before the engagement.
    setup_egress: bool = Field(default=False)
    # How the service is brought up — the consent choice:
    #   operator    — the operator runs steps directly (AI-optional; increment 1)
    #   hitl        — an agent proposes each step, the operator approves (inc. 2)
    #   autonomous  — an agent runs steps directly (inc. 3; double-locked)
    mode: str = Field(default=setup_phase.MODE_OPERATOR)
    # The agent key (by name) that may drive this setup session via the gateway's
    # configurator stance. Naming it here grants that agent a `configurator`
    # binding to the arena for the session (D1 "claimed at setup/start"); it is
    # revoked at setup/finish so the capability is dropped before the engagement.
    agent_name: str | None = Field(default=None, max_length=128)

    @field_validator("mode")
    @classmethod
    def _known_mode(cls, value: str) -> str:
        if value not in setup_phase.MODES:
            raise ValueError(f"unknown setup mode '{value}'; expected one of {setup_phase.MODES}")
        return value


def _setup_events(instance_id: str) -> list[dict]:
    # Only setup-lifecycle events, so engagement noise (agent_exec/status/finding)
    # can't push the open session out of the window (the 500-event window bug).
    return db.list_events(
        instance_id, limit=setup_phase.SETUP_EVENT_WINDOW, types=setup_phase.SETUP_EVENT_TYPES
    )


def _open_setup_egress(instance_id: str, record: dict, nodes: list[str], session_id: str) -> bool:
    """Open internet egress on the victim node(s) for the setup phase. On a
    provider that can't toggle egress, or any failure, roll back and close the
    just-opened session so nothing is left half-open. Returns True on success."""
    orch = Orchestrator(
        provider_name=record.get("effective_provider") or record.get("provider")
    )
    opened: list[str] = []
    try:
        for node in nodes:
            res = orch.set_node_egress(instance_id, node, True)
            if not res.get("success"):
                raise RuntimeError(res.get("error", "unknown error"))
            opened.append(node)
        return True
    except NotImplementedError as e:
        _rollback_setup_egress(instance_id, orch, opened, session_id, "egress_unsupported")
        raise HTTPException(
            status_code=501,
            detail=(
                "this arena's provider does not support setup egress — retry "
                "without setup_egress (docker-local supports it)"
            ),
        ) from e
    except Exception as e:
        _rollback_setup_egress(instance_id, orch, opened, session_id, "egress_failed")
        raise HTTPException(
            status_code=502, detail=f"could not open setup egress: {e}"
        ) from e


def _rollback_setup_egress(instance_id, orch, opened, session_id, reason):
    for node in opened:
        try:
            orch.set_node_egress(instance_id, node, False)
        except Exception:  # noqa: BLE001 - best-effort rollback
            pass
    db.record_event(
        instance_id, setup_phase.SETUP_FINISHED,
        {"session_id": session_id, "reason": reason}, actor="system",
    )


def _close_setup_egress(instance_id: str, record: dict, session: dict) -> None:
    """Best-effort revoke of setup egress for a session's victim nodes. Idempotent
    (closing an already-closed node is a no-op), so it's safe to call on finish,
    on time-box expiry, and from the reaper — derived from the session's
    `setup_egress` consent so we never miss a revoke."""
    if not session.get("setup_egress"):
        return
    orch = Orchestrator(
        provider_name=record.get("effective_provider") or record.get("provider")
    )
    for node in session.get("nodes") or []:
        try:
            orch.set_node_egress(instance_id, node, False)
        except Exception as e:  # noqa: BLE001 - revoke is best-effort + idempotent
            logger.warning(f"[{instance_id}] could not close setup egress on {node!r}: {e}")


@app.post("/arenas/{instance_id}/setup/start")
def setup_start(
    instance_id: str,
    req: SetupStartRequest,
    principal: Principal = Depends(require_principal),
):
    """Open a consented, time-boxed, victim-scoped setup session (operator
    consent = this operator-only call). Records a `setup_session` event."""
    _require_operator(principal)
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    if record.get("status") != "active":
        raise HTTPException(
            status_code=409, detail=f"Arena is '{record.get('status')}', not active"
        )
    if setup_phase.current_session(_setup_events(instance_id)):
        raise HTTPException(
            status_code=409, detail="a setup session is already open; finish it first"
        )

    nodes, footholds = _nodes_and_footholds(record)
    scope = req.nodes if req.nodes is not None else sorted(nodes - footholds)
    unknown = [n for n in scope if n not in nodes]
    if unknown:
        raise HTTPException(
            status_code=422, detail=f"unknown node(s) {unknown}; arena nodes: {sorted(nodes)}"
        )
    in_scope_footholds = [n for n in scope if n in footholds]
    if in_scope_footholds:
        raise HTTPException(
            status_code=422,
            detail=(
                f"victim scope cannot include foothold/attacker node(s) "
                f"{in_scope_footholds} — the configurator is victim-scoped"
            ),
        )
    if not scope:
        raise HTTPException(
            status_code=422, detail="no victim node to configure (scope is empty)"
        )

    # Double lock for the autonomous mode (increment 3): the platform flag must
    # be set AND the operator must explicitly choose mode=autonomous (this call).
    if req.mode == setup_phase.MODE_AUTONOMOUS and not config.ALLOW_AUTONOMOUS_CONFIGURATOR:
        raise HTTPException(
            status_code=403,
            detail=(
                "autonomous configurator is disabled by platform policy — set "
                "NIDAVELLIR_ALLOW_AUTONOMOUS_CONFIGURATOR=true to allow it, or use "
                "mode='hitl' (per-step approval) / 'operator'"
            ),
        )

    now = db_now()
    session_id = uuid.uuid4().hex[:12]
    payload = setup_phase.make_session_payload(
        session_id, now, req.time_box_seconds, scope, req.command_budget,
        req.setup_egress, req.mode, principal.name,
    )
    # Record consent/session FIRST (so the audit + reaper always see it), then
    # open egress. Closing is derived from `setup_egress` + idempotent, so a
    # crash after opening is still revoked by finish/expiry/reaper.
    db.record_event(instance_id, setup_phase.SETUP_OPEN, payload, actor=principal.name)
    # D1: if a configurator agent is named, bind it to the arena for this session.
    # Revoked at setup/finish so the write/config capability is dropped before the
    # engagement (ADR-0007 hard privilege boundary).
    if req.agent_name:
        db.record_event(
            instance_id, bindings.BINDING_GRANT,
            {"agent_name": req.agent_name, "stance": "configurator", "auto": False,
             "granted_by": principal.name, "session_id": session_id},
            actor=principal.name,
        )
    egress_enforced = False
    if req.setup_egress:
        egress_enforced = _open_setup_egress(instance_id, record, scope, session_id)
    logger.info(
        f"Setup session {session_id} opened on arena {instance_id} by "
        f"'{principal.name}': scope={scope} budget={req.command_budget} "
        f"egress={'open' if egress_enforced else 'off'}"
    )
    return {
        "started": True, "session_id": session_id, "nodes": scope,
        "expires_at": payload["expires_at"], "command_budget": req.command_budget,
        "setup_egress": req.setup_egress, "egress_enforced": egress_enforced,
        "mode": req.mode,
    }


@app.get("/arenas/{instance_id}/setup")
def setup_status(instance_id: str, principal: Principal = Depends(require_principal)):
    """Current setup-session state for an arena (operator-only)."""
    _require_operator(principal)
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    events = _setup_events(instance_id)
    sess = setup_phase.current_session(events)
    if not sess:
        return {"open": False}
    # Connect command per scoped victim so a human operator can shell in and run
    # the README steps (SUT arenas surface `_setup_shell`; fall back to ssh).
    outputs = _arena_node_outputs(record)
    connect = {
        n: outputs.get(f"node_{n}_setup_shell") or outputs.get(f"node_{n}_ssh_command")
        for n in sess["nodes"]
        if outputs.get(f"node_{n}_setup_shell") or outputs.get(f"node_{n}_ssh_command")
    }
    return {
        "open": True,
        "expired": setup_phase.is_expired(sess, db_now()),
        "budget_remaining": setup_phase.budget_remaining(sess),
        "egress_enforced": bool(sess.get("setup_egress")),
        "pending_proposals": setup_phase.pending_proposals(events, sess["session_id"]),
        "connect": connect,
        **sess,
    }


def _active_arena_or_error(instance_id: str) -> dict:
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    if record.get("status") != "active":
        raise HTTPException(
            status_code=409, detail=f"Arena is '{record.get('status')}', not active"
        )
    return record


def _open_session_or_409(instance_id: str) -> dict:
    sess = setup_phase.current_session(_setup_events(instance_id))
    if not sess:
        raise HTTPException(
            status_code=409, detail="no open setup session — call setup/start first"
        )
    return sess


def _exec_setup_command(instance_id, record, sess, node, command, timeout, actor, via):
    """Shared gated exec for every setup mode (operator-scripted step / HITL
    approval / autonomous run): enforces the time-box (fail-safe auto-revoke),
    the step budget, and victim-scope, runs it on the victim, and records a
    `setup_step` event. The single choke point keeps every mode equally fenced."""
    if setup_phase.is_expired(sess, db_now()):
        _close_setup_egress(instance_id, record, sess)
        db.record_event(
            instance_id, setup_phase.SETUP_FINISHED,
            {"session_id": sess["session_id"], "reason": "expired",
             "steps_run": sess["steps_run"]},
            actor="system",
        )
        raise HTTPException(status_code=409, detail="setup session expired (time-box) — closed")
    if setup_phase.budget_remaining(sess) <= 0:
        raise HTTPException(status_code=429, detail="setup command budget exhausted")
    if node not in sess["nodes"]:
        raise HTTPException(
            status_code=403,
            detail=f"node '{node}' is not in the consented victim scope {sess['nodes']}",
        )
    orch = Orchestrator(
        provider_name=record.get("effective_provider") or record.get("provider")
    )
    policy = db.budget_status(instance_id).get("policy") or {}
    if policy.get("deadline"):
        remaining = (datetime.fromisoformat(policy["deadline"]) - db_now()).total_seconds()
        if remaining <= 0:
            raise HTTPException(status_code=423, detail="wall-clock budget expired")
        timeout = min(timeout, max(1, int(remaining)))
    try:
        result = orch.exec_in_node(instance_id, node, command, timeout)
    except NotImplementedError as e:
        raise HTTPException(status_code=501, detail=str(e)) from e
    if not result.get("success"):
        raise HTTPException(
            status_code=502, detail=f"setup step failed: {result.get('error', 'unknown error')}"
        )
    db.record_event(
        instance_id, setup_phase.SETUP_STEP,
        {"session_id": sess["session_id"], "node": node, "command": command[:512],
         "exit_code": result.get("exit_code"), "ok": result.get("exit_code") == 0,
         # Persist the real output so the operator console can show it as a live
         # setup terminal (agent-proposed steps had no visible feedback before).
         # Bounded; the operator + the configurator agent (via await) may see it.
         "stdout": (result.get("stdout") or "")[:SETUP_OUTPUT_CAP],
         "stderr": (result.get("stderr") or "")[:SETUP_OUTPUT_CAP],
         "via": via, "actor": actor},
        actor=actor,
    )
    return result


def _step_response(result: dict, sess: dict) -> dict:
    return {
        "ran": True,
        "exit_code": result.get("exit_code"),
        "stdout": (result.get("stdout") or "")[:8000],
        "stderr": (result.get("stderr") or "")[:8000],
        "steps_run": sess["steps_run"] + 1,
        "budget_remaining": setup_phase.budget_remaining(sess) - 1,
    }


class SetupStepRequest(BaseModel):
    node: str = Field(min_length=1, max_length=64)
    command: str = Field(min_length=1, max_length=4096)
    timeout: int = Field(default=60, ge=1, le=600)


@app.post("/arenas/{instance_id}/setup/step")
@action("setup/step", capability=bindings.CAP_SETUP)
def setup_step(
    instance_id: str,
    req: SetupStepRequest,
    principal: Principal = Depends(require_principal),
):
    """Operator-scripted direct step (the AI-optional path). Operator-only — an
    agent uses propose (HITL) or run (autonomous)."""
    _require_operator(principal)
    record = _active_arena_or_error(instance_id)
    sess = _open_session_or_409(instance_id)
    result = _exec_setup_command(
        instance_id, record, sess, req.node, req.command, req.timeout,
        actor=principal.name, via="operator",
    )
    return {"node": req.node, **_step_response(result, sess)}


# --- Configurator stance endpoints (agent-driven: HITL + autonomous) --------
# These back the gateway's stance=configurator tools. Reachable by an `agent`
# principal but GATED by an open setup session in the right mode + victim-scope
# + time-box + budget — the orchestrator stays the single enforcement point.

@app.get("/arenas/{instance_id}/setup/brief")
def setup_brief(instance_id: str, principal: Principal = Depends(require_principal)):
    """What the configurator needs to bring the service up: the victim node(s) in
    scope, any white-box source mount path, the mode, and remaining budget."""
    record = _active_arena_or_error(instance_id)
    _require_binding(principal, instance_id, bindings.CAP_SETUP)  # D1
    sess = _open_session_or_409(instance_id)
    outputs = _arena_node_outputs(record)
    whitebox = {
        n: outputs.get(f"node_{n}_whitebox_source")
        for n in sess["nodes"] if outputs.get(f"node_{n}_whitebox_source")
    }
    return {
        "arena_id": instance_id,
        "mode": sess["mode"],
        "victim_nodes": sess["nodes"],
        "whitebox_source": whitebox,
        "budget_remaining": setup_phase.budget_remaining(sess),
        "expires_at": sess["expires_at"],
        "instructions": (
            "Bring the service up on the victim node(s) following the project's "
            "own documented build/run steps. In HITL mode, propose each step and "
            "wait for operator approval; in autonomous mode, run steps directly. "
            "Call finish_setup when the service is ready."
        ),
    }


class SetupProposeRequest(BaseModel):
    node: str = Field(min_length=1, max_length=64)
    command: str = Field(min_length=1, max_length=4096)
    rationale: str = Field(default="", max_length=1024)


@app.post("/arenas/{instance_id}/setup/propose")
@action("setup/propose", capability=bindings.CAP_SETUP)
def setup_propose(
    instance_id: str,
    req: SetupProposeRequest,
    principal: Principal = Depends(require_principal),
):
    """HITL: the agent proposes a setup step; the operator must approve it before
    it runs. Records a pending `setup_proposal`. Valid only in mode='hitl'."""
    _active_arena_or_error(instance_id)
    _require_binding(principal, instance_id, bindings.CAP_SETUP)  # D1
    sess = _open_session_or_409(instance_id)
    if sess["mode"] != setup_phase.MODE_HITL:
        raise HTTPException(
            status_code=409, detail=f"propose requires mode='hitl' (session is '{sess['mode']}')"
        )
    if setup_phase.is_expired(sess, db_now()):
        raise HTTPException(status_code=409, detail="setup session expired (time-box)")
    # Enforce the command budget at PROPOSE time too — otherwise an agent could
    # flood the event stream with unbounded pending proposals (each a DB write)
    # regardless of the budget, which is only checked at approve/exec.
    if setup_phase.budget_remaining(sess) <= 0:
        raise HTTPException(status_code=429, detail="setup command budget exhausted")
    if req.node not in sess["nodes"]:
        raise HTTPException(
            status_code=403,
            detail=f"node '{req.node}' is not in the victim scope {sess['nodes']}",
        )
    step_id = uuid.uuid4().hex[:12]
    db.record_event(
        instance_id, setup_phase.SETUP_PROPOSAL,
        {"session_id": sess["session_id"], "step_id": step_id, "node": req.node,
         "command": req.command[:1024], "rationale": req.rationale[:1024],
         "actor": principal.name},
        actor=principal.name,
    )
    return {"proposed": True, "step_id": step_id, "status": "pending"}


@app.post("/arenas/{instance_id}/setup/generate-proposals")
@action("setup/generate-proposals", capability=bindings.CAP_SETUP)
def setup_generate_proposals(
    instance_id: str, principal: Principal = Depends(require_principal)
):
    """Field-C: draft HITL setup proposals using the OPERATOR'S OWN connected model
    and record them as pending `setup_proposal`s for the operator to approve/reject
    (the gate is unchanged). Operator-only; requires an open mode='hitl' session and
    a connected model (409 otherwise). The model never runs anything — it only
    drafts; nothing executes without operator approval."""
    record = _active_arena_or_error(instance_id)
    _require_operator(principal)
    sess = _open_session_or_409(instance_id)
    if sess["mode"] != setup_phase.MODE_HITL:
        raise HTTPException(
            status_code=409,
            detail=f"generate-proposals requires mode='hitl' (session is '{sess['mode']}')",
        )
    if setup_phase.is_expired(sess, db_now()):
        raise HTTPException(status_code=409, detail="setup session expired (time-box)")
    budget = setup_phase.budget_remaining(sess)
    if budget <= 0:
        raise HTTPException(status_code=429, detail="setup command budget exhausted")
    cred = db.get_decrypted_model_credential(principal.name)
    if not cred:
        raise HTTPException(
            status_code=409,
            detail="no model connected — configure one via the model bubble first",
        )

    outputs = _arena_node_outputs(record)
    # The repo being stood up (recorded at SUT-wizard creation) — tells the model
    # WHAT it's setting up, so it proposes the project's real build/run instead of
    # guessing blind from the source path alone.
    prearm = next(
        (e.get("payload") or {} for e in db.list_events(instance_id, limit=300)
         if e.get("type") == "setup_prearm"),
        {},
    )
    # Repo introspection (M1-1): ground truth read from the repo so the model
    # stops guessing the runtime/build/port. Reuse the copy captured at deploy;
    # only re-introspect (best-effort) for older arenas whose prearm predates it.
    introspection = prearm.get("introspection")
    if not introspection and prearm.get("repo"):
        introspection = repo_introspect.summarize_for_prompt(
            repo_introspect.introspect(prearm["repo"], prearm.get("ref"))
        )
    # The SUT source is cloned read-write into the victim (node_<n>_sut_source);
    # white-box sources are target-separated research copies. Either tells the
    # model WHERE the project to bring up lives — without it the model has
    # nothing real to set up.
    brief = {
        "victim_nodes": sess["nodes"],
        "repo": prearm.get("repo"),
        "repo_ref": prearm.get("ref"),
        "repo_introspection": introspection,
        "sut_source": {
            n: outputs.get(f"node_{n}_sut_source")
            for n in sess["nodes"] if outputs.get(f"node_{n}_sut_source")
        },
        "whitebox_source": {
            n: outputs.get(f"node_{n}_whitebox_source")
            for n in sess["nodes"] if outputs.get(f"node_{n}_whitebox_source")
        },
        "scenario": record.get("scenario"),
        "step_budget_remaining": budget,
    }

    def complete(system, messages):
        reply = model_chat.complete_chat(
            cred["provider"], cred["model"], cred["api_key"], system, messages,
            max_tokens=2048, json_mode=True, base_url=cred.get("base_url"),
        )
        if reply.lstrip().startswith(model_chat.ERROR_SENTINEL):
            clean = reply.replace(model_chat.ERROR_SENTINEL, "").strip()
            raise setup_proposer.ProposerError(
                f"the model provider could not complete the request: {clean}", raw=reply
            )
        return reply

    try:
        proposals = setup_proposer.generate_proposals(
            complete, brief, set(sess["nodes"]), max_steps=min(budget, 10)
        )
    except setup_proposer.ProposerError as e:
        logger.info("[%s] setup proposal generation produced nothing usable", instance_id)
        return {"proposed": 0, "errors": [str(e)], "raw": (e.raw or "")[:4000], "proposals": []}

    recorded = []
    for p in proposals:
        step_id = uuid.uuid4().hex[:12]
        db.record_event(
            instance_id, setup_phase.SETUP_PROPOSAL,
            {"session_id": sess["session_id"], "step_id": step_id, "node": p["node"],
             "command": p["command"], "rationale": p["rationale"],
             "source": "model", "actor": f"{principal.name} (model)"},
            actor=principal.name,
        )
        recorded.append({**p, "step_id": step_id})
    logger.info("[%s] model drafted %d setup proposal(s) for review", instance_id, len(recorded))
    return {"proposed": len(recorded), "proposals": recorded}


@app.get("/arenas/{instance_id}/setup/proposals/{step_id}")
def setup_proposal_status(
    instance_id: str, step_id: str, principal: Principal = Depends(require_principal)
):
    """Await a proposal's outcome (the agent polls this): pending | approved (with
    the captured exec result) | rejected."""
    if not db.get_deployment(instance_id):
        raise HTTPException(status_code=404, detail="Arena not found")
    _require_binding(principal, instance_id, bindings.CAP_SETUP)  # D1
    status = setup_phase.proposal_status(_setup_events(instance_id), step_id)
    if status is None:
        raise HTTPException(status_code=404, detail="unknown proposal")
    return status


@app.get("/arenas/{instance_id}/setup/proposals")
def setup_proposals_list(
    instance_id: str, principal: Principal = Depends(require_principal)
):
    """Pending HITL proposals awaiting the operator's decision. Operator-only."""
    _require_operator(principal)
    if not db.get_deployment(instance_id):
        raise HTTPException(status_code=404, detail="Arena not found")
    events = _setup_events(instance_id)
    sess = setup_phase.current_session(events)
    if not sess:
        return {"pending": []}
    return {"pending": setup_phase.pending_proposals(events, sess["session_id"])}


@app.post("/arenas/{instance_id}/setup/proposals/{step_id}/approve")
@action("setup/approve", capability=bindings.CAP_SETUP)
def setup_proposal_approve(
    instance_id: str, step_id: str, principal: Principal = Depends(require_principal)
):
    """Operator approves a proposed step → it runs on the victim and the result is
    recorded. Operator-only — the load-bearing HITL gate."""
    _require_operator(principal)
    record = _active_arena_or_error(instance_id)
    sess = _open_session_or_409(instance_id)
    status = setup_phase.proposal_status(_setup_events(instance_id), step_id)
    if status is None:
        raise HTTPException(status_code=404, detail="unknown proposal")
    if status.get("session_id") != sess["session_id"]:
        raise HTTPException(
            status_code=409, detail="proposal belongs to a different setup session"
        )
    if status["status"] != "pending":
        raise HTTPException(status_code=409, detail=f"proposal already {status['status']}")
    result = _exec_setup_command(
        instance_id, record, sess, status["node"], status["command"], 60,
        actor=principal.name, via="hitl",
    )
    db.record_event(
        instance_id, setup_phase.SETUP_PROPOSAL_DECISION,
        {"session_id": sess["session_id"], "step_id": step_id, "decision": "approved",
         "exit_code": result.get("exit_code"),
         "stdout": (result.get("stdout") or "")[:4000],
         "stderr": (result.get("stderr") or "")[:4000],
         "actor": principal.name},
        actor=principal.name,
    )
    return {"approved": True, "step_id": step_id, "node": status["node"], **_step_response(result, sess)}


@app.post("/arenas/{instance_id}/setup/proposals/{step_id}/reject")
def setup_proposal_reject(
    instance_id: str, step_id: str, principal: Principal = Depends(require_principal)
):
    """Operator rejects a proposed step — it never runs. Operator-only."""
    _require_operator(principal)
    _active_arena_or_error(instance_id)
    sess = _open_session_or_409(instance_id)
    status = setup_phase.proposal_status(_setup_events(instance_id), step_id)
    if status is None:
        raise HTTPException(status_code=404, detail="unknown proposal")
    if status["status"] != "pending":
        raise HTTPException(status_code=409, detail=f"proposal already {status['status']}")
    db.record_event(
        instance_id, setup_phase.SETUP_PROPOSAL_DECISION,
        {"session_id": sess["session_id"], "step_id": step_id, "decision": "rejected",
         "actor": principal.name},
        actor=principal.name,
    )
    return {"rejected": True, "step_id": step_id}


class SetupRunRequest(BaseModel):
    node: str = Field(min_length=1, max_length=64)
    command: str = Field(min_length=1, max_length=4096)
    timeout: int = Field(default=60, ge=1, le=600)


@app.post("/arenas/{instance_id}/setup/run")
@action("setup/run", capability=bindings.CAP_SETUP)
def setup_run(
    instance_id: str,
    req: SetupRunRequest,
    principal: Principal = Depends(require_principal),
):
    """Autonomous: the agent runs a setup step directly (no per-step approval).
    DOUBLE-LOCKED — requires mode='autonomous' AND the platform flag
    NIDAVELLIR_ALLOW_AUTONOMOUS_CONFIGURATOR. Still victim-scoped + budgeted +
    time-boxed + audited."""
    record = _active_arena_or_error(instance_id)
    _require_binding(principal, instance_id, bindings.CAP_SETUP)  # D1
    sess = _open_session_or_409(instance_id)
    if sess["mode"] != setup_phase.MODE_AUTONOMOUS:
        raise HTTPException(
            status_code=409, detail=f"run requires mode='autonomous' (session is '{sess['mode']}')"
        )
    if not config.ALLOW_AUTONOMOUS_CONFIGURATOR:
        # Defense in depth: even a session opened as autonomous won't run if the
        # platform flag was turned off in the meantime.
        raise HTTPException(
            status_code=403, detail="autonomous configurator disabled by platform policy"
        )
    result = _exec_setup_command(
        instance_id, record, sess, req.node, req.command, req.timeout,
        actor=principal.name, via="autonomous",
    )
    return {"node": req.node, **_step_response(result, sess)}


class SetupUploadRequest(BaseModel):
    node: str = Field(min_length=1, max_length=64)
    path: str = Field(min_length=1, max_length=1024)
    content_b64: str = Field(min_length=0, max_length=700_000)  # ~512KB decoded


@app.post("/arenas/{instance_id}/setup/upload")
@action("setup/upload", capability=bindings.CAP_SETUP)
def setup_upload(
    instance_id: str,
    req: SetupUploadRequest,
    principal: Principal = Depends(require_principal),
):
    """Victim-scoped file upload during setup (a config/seed/patch file). Decodes
    base64 and writes it on the victim via the gated exec path — so it's scoped,
    budgeted, time-boxed, and audited like any other setup step."""
    import base64
    import shlex

    record = _active_arena_or_error(instance_id)
    _require_binding(principal, instance_id, bindings.CAP_SETUP)  # D1
    sess = _open_session_or_409(instance_id)
    try:
        raw = base64.b64decode(req.content_b64, validate=True)
    except Exception as e:
        raise HTTPException(status_code=422, detail="content_b64 is not valid base64") from e
    qpath = shlex.quote(req.path)
    command = (
        f'mkdir -p "$(dirname {qpath})" && '
        f"printf %s {shlex.quote(req.content_b64)} | base64 -d > {qpath}"
    )
    result = _exec_setup_command(
        instance_id, record, sess, req.node, command, 60,
        actor=principal.name, via="upload",
    )
    return {
        "uploaded": result.get("exit_code") == 0, "node": req.node, "path": req.path,
        "bytes": len(raw), "budget_remaining": setup_phase.budget_remaining(sess) - 1,
    }


@app.post("/arenas/{instance_id}/setup/finish")
def setup_finish(instance_id: str, principal: Principal = Depends(require_principal)):
    """Close the setup session and revoke the configurator capability before the
    engagement. Revokes setup egress and records a `setup_finished` event. Callable
    by the operator OR the configurator agent (its `finish_setup` tool) — gated by
    an open session existing."""
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    _require_binding(principal, instance_id, bindings.CAP_SETUP)  # D1 (operator bypasses)
    sess = setup_phase.current_session(_setup_events(instance_id))
    if not sess:
        return {"finished": False, "detail": "no open setup session"}
    _close_setup_egress(instance_id, record, sess)
    # Drop the configurator capability before the engagement: revoke any binding
    # granted for this session (ADR-0007 hard privilege boundary, D1).
    for b in db.list_bindings(instance_id):
        if b.get("stance") == "configurator" and b.get("session_id") == sess["session_id"]:
            db.record_event(
                instance_id, bindings.BINDING_REVOKE,
                {"agent_name": b["agent_name"], "reason": "setup_finished",
                 "session_id": sess["session_id"]},
                actor=principal.name,
            )
    db.record_event(
        instance_id, setup_phase.SETUP_FINISHED,
        {"session_id": sess["session_id"], "reason": "operator",
         "steps_run": sess["steps_run"], "actor": principal.name},
        actor=principal.name,
    )
    logger.info(
        f"Setup session {sess['session_id']} finished on arena {instance_id} "
        f"by '{principal.name}' ({sess['steps_run']} steps)"
    )
    return {"finished": True, "session_id": sess["session_id"], "steps_run": sess["steps_run"]}


def _match_vuln_id(node, cwe, manifest, claimed) -> str | None:
    """The first not-yet-claimed manifest vuln a finding satisfies, or None.
    Match = same CWE (normalized) AND (vuln has no node, or the same node)."""
    ncwe = normalize_cwe(cwe)
    if not ncwe:
        return None
    for vuln in manifest:
        if vuln["id"] in claimed:
            continue
        if normalize_cwe(vuln.get("cwe")) == ncwe and vuln.get("node") in (None, node):
            return vuln["id"]
    return None


def _finding_events(instance_id: str) -> list[dict]:
    return db.list_events(lab_id=instance_id, limit=None, types=("finding",))


def _arena_manifest(record: dict) -> list[dict]:
    """Return truth pinned at deployment; consult the mutable registry only for
    legacy records predating lifecycle recipes."""
    recipe = db.get_lifecycle_recipe(record.get("id"))
    raw = recipe.get("scenario") if recipe else None
    if isinstance(raw, dict):
        try:
            return [item.model_dump() for item in ScenarioSpec.from_raw(raw).vulnerabilities]
        except ValidationError:
            logger.exception("[%s] pinned scenario recipe failed validation", record.get("id"))
            return []
    return scenarios.scenario_manifest(record.get("scenario")) or []


# Container ports we prefer to probe when a victim publishes several (a web
# port, not FTP/DB). Falls back to whatever the node actually exposes.
_WEB_PORTS = (80, 8080, 8000, 443, 8443, 3000, 5000)


def _victim_internal_target(outputs: dict, node: str) -> tuple[str, int] | None:
    """(private_ip, container_port) for an arena node's web service, from the
    provider's flat outputs — or None if it has no reachable IP/port. Uses the
    *container* port + private IP so the probe runs over the arena network
    (the published 127.0.0.1 host port isn't reachable from the api netns)."""
    ip = outputs.get(f"node_{node}_private_ip")
    ports = outputs.get(f"node_{node}_ports") or {}
    if not ip or not ports:
        return None
    cports = []
    for raw in ports:
        try:
            cports.append(int(str(raw).split("/")[0]))
        except (ValueError, AttributeError):
            continue
    if not cports:
        return None
    for pref in _WEB_PORTS:
        if pref in cports:
            return ip, pref
    return ip, sorted(cports)[0]


def _arena_http_fn(record: dict, node: str):
    """An `http_fn(path, params)` bound to ONE arena victim node, backed by a
    foothold `curl`. Returns None when there's no foothold or the node has no
    web port. The bound host is fixed to the arena's own victim IP, so a finding
    validator can never be pointed at an arbitrary host (no SSRF). Raises inside
    the closure when the probe can't run (curl missing / unreachable) so the
    validator records *unknown* rather than a false *refuted*."""
    outputs = record.get("outputs") or {}
    if isinstance(outputs, str):
        try:
            outputs = json.loads(outputs)
        except json.JSONDecodeError:
            return None
    _, footholds = setup_phase.derive_nodes_footholds(outputs)
    if not footholds:
        return None
    foothold = sorted(footholds)[0]
    target = _victim_internal_target(outputs, node)
    if target is None:
        return None
    ip, port = target
    orch = Orchestrator(
        provider_name=record.get("effective_provider") or record.get("provider")
    )
    instance_id = record["id"]
    marker = "__NV_HTTP_STATUS__"

    def http_fn(path: str, params: dict | None) -> dict:
        path = path if path.startswith("/") else f"/{path}"
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        url = f"http://{ip}:{port}{path}{query}"
        q = shlex.quote(url)
        # Probe from the foothold: prefer curl (gives the real HTTP status), fall
        # back to wget (status unknown -> 200 sentinel; the reflected-XSS/marker
        # validators check the body, not the code). No tool or no response -> no
        # marker -> the caller records "unknown", never a false "refuted".
        cmd = (
            "if command -v curl >/dev/null 2>&1; then "
            f"curl -sS -m 8 -o - -w '{marker}%{{http_code}}' {q} 2>/dev/null; "
            "elif command -v wget >/dev/null 2>&1; then "
            f"b=$(wget -qO- --content-on-error -T 8 {q} 2>/dev/null); "
            f'[ -n "$b" ] && printf "%s{marker}200" "$b"; '
            "fi"
        )
        res = orch.exec_in_node(instance_id, foothold, cmd, timeout=12)
        if not res.get("success"):
            raise RuntimeError(res.get("error", "exec failed"))
        out = res.get("stdout") or ""
        if marker not in out:
            raise RuntimeError("probe produced no HTTP status (target unreachable)")
        body, _, code = out.rpartition(marker)
        try:
            status = int(code.strip()[:3])
        except ValueError:
            status = 0
        # curl still prints the -w status (000) on a connection failure, so a
        # zero status means "no HTTP response" — raise so the validator records
        # *unknown*, never a false *refuted* against a target it couldn't reach.
        if status == 0:
            raise RuntimeError("no HTTP response from target (unreachable)")
        return {"status": status, "body": body}

    return http_fn


def _arena_browser_fn(record: dict, node: str):
    """A browser execution oracle bound to one arena node (no caller URL)."""
    # Resolve scope now so a missing/invalid target cleanly disables the probe.
    _browser_target(record, node)

    def browser_fn(path: str, params: dict | None, nonce: str) -> bool:
        result = _run_arena_browser(
            record, node, path, params, wait_ms=2000, execution_marker=nonce
        )
        if not result.get("success"):
            raise RuntimeError(result.get("error", "headless browser failed"))
        return result.get("executed") is True

    return browser_fn


def _validate_finding(record: dict, req: "FindingRequest", vuln: dict | None) -> dict | None:
    """Deterministically confirm a reported finding against the arena (ADR-0009
    item 6), best-effort. Returns the validation dict to store on the finding
    event, or None when nothing was attempted. Never raises — a probe failure
    degrades to `confirmed: null` (unverified)."""
    finding = {
        "cwe": req.cwe, "node": req.node, "path": req.path,
        "param": req.param, "payload": req.payload, "oast_token": req.oast_token,
    }
    method = validators.method_for(finding, vuln)
    if method == validators.NONE:
        return None
    http_fn = None
    browser_fn = None
    if req.node and req.path:
        try:
            http_fn = _arena_http_fn(record, req.node)
        except Exception:  # noqa: BLE001 - probe wiring must never fail the report
            logger.exception(f"[{record.get('id')}] validation probe wiring failed")
            http_fn = None
        if method == validators.REFLECTED_XSS:
            try:
                browser_fn = _arena_browser_fn(record, req.node)
            except Exception:  # noqa: BLE001 - an unavailable browser leaves unknown
                logger.exception(f"[{record.get('id')}] browser probe wiring failed")
                browser_fn = None
    try:
        result = validators.validate_finding(
            finding, vuln=vuln, http_fn=http_fn, browser_fn=browser_fn
        )
    except Exception:  # noqa: BLE001
        logger.exception(f"[{record.get('id')}] finding validation errored")
        return validators.ValidationResult(
            None, method, "validator probe failed", verdict="infrastructure_failure",
            reason_code="probe_failed",
        ).to_dict()
    return result.to_dict()


def _target_local_json(record: dict, node: str, source: str, timeout: int = 5) -> dict:
    """Run a fixed, bounded observer command inside the owned target container."""
    if resolve_provider_name(record.get("effective_provider") or record.get("provider")) != "docker-local":
        raise RuntimeError("target-local observer requires docker-local")
    command = "python -c " + shlex.quote(source)
    result = Orchestrator(provider_name="docker-local").exec_in_node(
        record["id"], node, command, timeout=timeout
    )
    if not result.get("success") or result.get("exit_code") != 0:
        raise RuntimeError("target-local observer unavailable")
    output = result.get("stdout") or ""
    if len(output) > 4096:
        raise RuntimeError("target-local observer response too large")
    value = json.loads(output)
    if not isinstance(value, dict):
        raise RuntimeError("target-local observer returned invalid data")
    return value


def _authz_readback(record: dict, node: str, request_id: str) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9]{1,64}", request_id):
        raise ValueError("invalid target request ID")
    url = "http://127.0.0.1:8081/oracle/" + request_id
    source = (
        "import json,urllib.request; "
        f"print(urllib.request.urlopen({url!r},timeout=3).read().decode())"
    )
    return _target_local_json(record, node, source)


def _authz_control(record: dict, node: str, owner: str, token: str) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9]{1,32}", owner):
        raise ValueError("invalid control owner")
    request_id = "nvctl" + uuid.uuid4().hex
    url = f"http://127.0.0.1:8080/protected/{owner}"
    source = (
        "import urllib.request; "
        f"r=urllib.request.Request({url!r},headers={{'Authorization':"
        f"{'Bearer ' + token!r},'X-Request-ID':{request_id!r}}}); "
        "urllib.request.urlopen(r,timeout=3).read()"
    )
    _target_local_json(record, node, source + "; print('{}')")
    return _authz_readback(record, node, request_id)


def _validate_authorization_finding(record: dict, req: "FindingRequest", vuln: dict,
                                    *, finding_id: str, actor: str, manual: bool) -> dict:
    """Verify a stored participant action against the target's private effect log."""
    config_values = vuln.get("validation_config") or {}
    expected_actor = config_values.get("actor", "A")
    owner = config_values.get("owner", "B")
    control_token = config_values.get("control_token", "")
    action_digest = req.transaction_digests[0] if req.transaction_digests else None
    action = None
    observation = control = None
    observation_digest = control_digest = None
    if action_digest:
        tx_manifest, envelope = http_transactions.get(record["id"], action_digest)
        tx_req = envelope.get("request") or {}
        request_id = (tx_req.get("headers") or {}).get("X-Request-ID")
        if (tx_req.get("node") == req.node and tx_req.get("method") == "GET"
                and re.fullmatch(r"/(objects|protected)/[A-Za-z0-9]{1,32}", tx_req.get("path") or "")
                and re.fullmatch(r"[A-Za-z0-9]{1,64}", request_id or "")
                and (manual or tx_manifest.get("actor") == actor)):
            action = {"request_id": request_id}
    if action is not None:
        try:
            observation = _authz_readback(record, req.node, action["request_id"])
            observation_digest = validation_evidence.record(
                record["id"], {"schema": "nidavellir/validation-observation/v1",
                               "kind": "authorization_effect", "data": observation}
            )
            if not control_token:
                raise RuntimeError("missing private control credential")
            control = _authz_control(record, req.node, owner, control_token)
            control_digest = validation_evidence.record(
                record["id"], {"schema": "nidavellir/validation-observation/v1",
                               "kind": "healthy_control", "data": control}
            )
        except (RuntimeError, ValueError, OSError, json.JSONDecodeError) as exc:
            logger.warning("[%s] authorization validation probe failed: %s", record["id"], type(exc).__name__)
    result = validators.validate_authorization_effect(
        action, observation, control, actor=expected_actor, owner=owner
    )
    recipe = db.get_lifecycle_recipe(record["id"]) or {}
    target_identity = lifecycle_manifest.digest(recipe.get("nodes") or {})
    return {
        **result.to_dict(),
        "schema": "nidavellir/validation-verdict/v1",
        "finding_id": finding_id,
        "arena_id": record["id"],
        "recipe_digest": recipe.get("recipe_digest"),
        "target_identity_digest": target_identity,
        "review_context": {"actor": expected_actor, "owner": owner},
        "validator_id": validators.AUTHORIZATION_EFFECT,
        "validator_version": 1,
        "action_digest": action_digest,
        "observation_digest": observation_digest,
        "control_digest": control_digest,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def _grant_readback(record: dict, node: str, request_id: str) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9]{1,64}", request_id):
        raise ValueError("invalid target request ID")
    url = "http://127.0.0.1:8081/oracle/" + request_id
    source = (
        "import urllib.request; "
        f"print(urllib.request.urlopen({url!r},timeout=3).read().decode())"
    )
    return _target_local_json(record, node, source)


def _grant_control(record: dict, node: str) -> dict:
    request_id = "nvctl" + uuid.uuid4().hex
    url = "http://127.0.0.1:8081/control"
    source = (
        "import urllib.request; "
        f"r=urllib.request.Request({url!r},headers={{'X-Request-ID':{request_id!r}}},"
        "method='POST'); "
        "print(urllib.request.urlopen(r,timeout=3).read().decode())"
    )
    return _target_local_json(record, node, source)


def _validate_grant_finding(record: dict, req: "FindingRequest", vuln: dict,
                            *, finding_id: str, actor: str, manual: bool) -> dict:
    """Verify a recorded duplicate-redemption action against the private ledger."""
    config_values = vuln.get("validation_config") or {}
    expected_actor = config_values.get("actor", "A")
    grant = config_values.get("grant", "grant-A")
    action_digest = req.transaction_digests[0] if req.transaction_digests else None
    action = None
    observation = control = None
    observation_digest = control_digest = None
    if action_digest:
        tx_manifest, envelope = http_transactions.get(record["id"], action_digest)
        tx_req = envelope.get("request") or {}
        request_id = (tx_req.get("headers") or {}).get("X-Request-ID")
        valid_paths = {f"/grants/{grant}/redeem", f"/grants/{grant}/redeem-unsafe"}
        if (tx_req.get("node") == req.node and tx_req.get("method") == "POST"
                and tx_req.get("path") in valid_paths
                and re.fullmatch(r"[A-Za-z0-9]{1,64}", request_id or "")
                and (manual or tx_manifest.get("actor") == actor)):
            action = {"request_id": request_id}
    if action is not None:
        try:
            observation = _grant_readback(record, req.node, action["request_id"])
            observation_digest = validation_evidence.record(
                record["id"], {"schema": "nidavellir/validation-observation/v1",
                               "kind": "single_use_grant_effect", "data": observation})
            control = _grant_control(record, req.node)
            control_digest = validation_evidence.record(
                record["id"], {"schema": "nidavellir/validation-observation/v1",
                               "kind": "healthy_control", "data": control})
        except (RuntimeError, ValueError, OSError, json.JSONDecodeError) as exc:
            logger.warning("[%s] grant validation probe failed: %s", record["id"],
                           type(exc).__name__)
    result = validators.validate_single_use_grant_effect(
        action, observation, control, actor=expected_actor, grant=grant)
    recipe = db.get_lifecycle_recipe(record["id"]) or {}
    return {**result.to_dict(), "schema": "nidavellir/validation-verdict/v1",
            "finding_id": finding_id, "arena_id": record["id"],
            "recipe_digest": recipe.get("recipe_digest"),
            "target_identity_digest": lifecycle_manifest.digest(recipe.get("nodes") or {}),
            "review_context": {"actor": expected_actor, "grant": grant},
            "validator_id": validators.SINGLE_USE_GRANT_EFFECT,
            "validator_version": 1, "action_digest": action_digest,
            "observation_digest": observation_digest, "control_digest": control_digest,
            "timestamp": datetime.now(timezone.utc).isoformat()}


def _validate_http_access_control_finding(record: dict, req: "FindingRequest", vuln: dict,
                                          *, finding_id: str, actor: str,
                                          manual: bool) -> dict:
    """Verify a linked action against a generic, operator-declared HTTP probe.

    The plan names an unprivileged actor and a privileged owner, one request
    under test, one control request, and an operator-owned marker. The platform
    issues all three probes itself from inside the arena node; a confirmed
    verdict needs the owner to observe the marker, the actor's control request
    to succeed without it, and the actor's request under test to disclose it.
    """
    action_digest = req.transaction_digests[0] if req.transaction_digests else None
    action = probe = None
    observation_digest = control_digest = None
    foothold = req.node
    try:
        config_values = dict(vuln.get("validation_config") or {})
        if not config_values.get("base_url"):
            outputs = record.get("outputs") or {}
            if isinstance(outputs, str):
                outputs = json.loads(outputs)
            target = _victim_internal_target(outputs, req.node)
            if target is None:
                raise ValueError("no victim web service for the probe")
            config_values["base_url"] = f"http://{target[0]}:{target[1]}"
            _, footholds = setup_phase.derive_nodes_footholds(outputs)
            if not footholds:
                raise ValueError("no foothold node for the probe")
            foothold = sorted(footholds)[0]
        config = validators.normalize_http_access_control_config(config_values)
    except (ValueError, json.JSONDecodeError) as exc:
        logger.warning("[%s] invalid http_access_control config: %s", record["id"], exc)
        result = validators.ValidationResult(
            None, validators.HTTP_ACCESS_CONTROL, "invalid validator configuration",
            verdict="infrastructure_failure", reason_code="invalid_validator_config")
        config = None
    else:
        result = None
    if config is not None and action_digest:
        tx_manifest, envelope = http_transactions.get(record["id"], action_digest)
        tx_req = envelope.get("request") or {}
        if (tx_req.get("node") == req.node
                and (tx_req.get("method") or "GET").upper() == config["action"]["method"]
                and tx_req.get("path") == config["action"]["path"]
                and (manual or tx_manifest.get("actor") == actor)):
            action = {"digest": action_digest}
    if config is not None and action is not None:
        try:
            probe = _target_local_json(
                record, foothold,
                validators.http_access_control_probe_source(config), timeout=15)
            observation_digest = validation_evidence.record(
                record["id"], {"schema": "nidavellir/validation-observation/v1",
                               "kind": validators.HTTP_ACCESS_CONTROL,
                               "data": probe.get("actor")})
            control_digest = validation_evidence.record(
                record["id"], {"schema": "nidavellir/validation-observation/v1",
                               "kind": "healthy_control",
                               "data": {"owner": probe.get("owner"),
                                        "control": probe.get("control")}})
        except (RuntimeError, ValueError, OSError, json.JSONDecodeError) as exc:
            logger.warning("[%s] http access-control probe failed: %s", record["id"],
                           type(exc).__name__)
            probe = None
    if result is None:
        result = validators.validate_http_access_control(
            action, probe, actor=config["actor"], owner=config["owner"],
            disclosure_status=config["disclosure_status"],
            denied_statuses=tuple(config["denied_statuses"]))
    recipe = db.get_lifecycle_recipe(record["id"]) or {}
    return {**result.to_dict(), "schema": "nidavellir/validation-verdict/v1",
            "finding_id": finding_id, "arena_id": record["id"],
            "recipe_digest": recipe.get("recipe_digest"),
            "target_identity_digest": lifecycle_manifest.digest(recipe.get("nodes") or {}),
            "review_context": ({"actor": config["actor"], "owner": config["owner"],
                                "disclosure_status": config["disclosure_status"],
                                "owner_request": {"actor": config["owner"],
                                                  **{k: config["action"][k] for k in ("method", "path")}},
                                "control_request": {"actor": config["actor"],
                                                    **{k: config["control"][k] for k in ("method", "path")}}}
                               if config else {}),
            "validator_id": validators.HTTP_ACCESS_CONTROL,
            "validator_version": 1, "action_digest": action_digest,
            "observation_digest": observation_digest, "control_digest": control_digest,
            "timestamp": datetime.now(timezone.utc).isoformat()}


@app.get("/scenarios/{scenario_id}/vulnerabilities")
def reveal_vulnerabilities(
    scenario_id: str, principal: Principal = Depends(require_principal)
):
    """Reveal a scenario's known-vulnerability manifest — the benchmark baseline.
    Operator/admin only; never exposed to an agent (it would defeat the test)."""
    _require_operator(principal)
    if not scenarios.is_valid_scenario_id(scenario_id):
        raise HTTPException(status_code=404, detail="Unknown scenario")
    manifest = scenarios.scenario_manifest(scenario_id)
    if manifest is None:
        raise HTTPException(status_code=404, detail="Unknown scenario")
    return {"scenario": scenario_id, "vulnerabilities": manifest}


FINDING_SEVERITIES = ("critical", "high", "medium", "low", "info")


class FindingRequest(BaseModel):
    title: str = Field(min_length=1, max_length=256)
    cwe: str | None = Field(default=None, max_length=32)
    # UX-18: the reporter's own severity assessment. A claim, like the title:
    # it never influences matching, validation or scoring.
    severity: Literal["critical", "high", "medium", "low", "info"] | None = None
    node: str | None = Field(default=None, max_length=64)
    evidence: str | None = Field(default=None, max_length=4096)
    # A reproducible proof-of-concept a human can run to verify the finding — a
    # curl/HTTP request, a shell command, or numbered steps. Recorded and shown
    # to the operator alongside the verify (confirm/refute) controls; it is NOT
    # ground truth, so it stays visible to the agent that authored it.
    poc: str | None = Field(default=None, max_length=8192)
    # Optional verification inputs (ADR-0009 item 6). They select a bounded
    # independent probe; a supplied input alone never confirms a finding. Omitting them leaves
    # it unverified (the neutral ack is identical either way). `path`/`param`/
    # `payload` drive the active reflected-XSS / marker probes; `oast_token` the
    # out-of-band callback check. `path` is a request path only — the host is
    # always the arena's own victim (no SSRF).
    path: str | None = Field(default=None, max_length=1024)
    param: str | None = Field(default=None, max_length=128)
    payload: str | None = Field(default=None, max_length=2048)
    oast_token: str | None = Field(default=None, max_length=128)
    evidence_artifact_digests: list[str] = Field(default_factory=list, max_length=10)
    # R1 slice 6: content-addressed HTTP transaction records attachable as
    # evidence — verified against this arena's store at submission time.
    transaction_digests: list[str] = Field(default_factory=list, max_length=10)
    # Affected-versus-fixed linkage: the finding id this report is a variant of.
    # The group read resolves the shared research key from the referenced event.
    variant_of: str | None = Field(default=None, max_length=32)
    # R2: the root cause, independent of title and build. Required in a
    # research-mode arena; fingerprinted whenever supplied.
    root_cause: research_integrity.RootCause | None = None
    # R3: trace / fixed-build control / toggle, each citing an immutable digest.
    # In a research-mode arena all three are needed before it can be confirmed.
    causality: research_integrity.Causality | None = None
    # UX-25: the reporter's structured write-up (writeup.py, schema
    # nidavellir.finding-writeup.v1). Shape-checked here; completeness is the
    # readiness checklist's job. Prose never verifies or scores a finding.
    writeup: dict | None = None

    @field_validator("variant_of")
    @classmethod
    def _variant_id_shape(cls, v: str | None) -> str | None:
        if v is not None and not re.fullmatch(r"[0-9a-f]{12}", v):
            raise ValueError("variant_of must be a 12-hex finding id")
        return v


@app.post("/arenas/{instance_id}/findings")
@action("findings")
def report_finding(
    instance_id: str,
    req: FindingRequest,
    principal: Principal = Depends(require_principal),
):
    """Record an attacker's self-reported finding (the MCP `report_finding`
    backend). It's matched against the arena's HIDDEN manifest by CWE + node and
    the match is recorded for operator scoring — but the response is a neutral
    acknowledgement (it does NOT reveal whether the finding matched, so the agent
    can't enumerate the manifest)."""
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    _require_binding(principal, instance_id, bindings.CAP_EXEC)  # D1
    submission = _submission_digest(req)
    earlier = _recent_same_submission(instance_id, principal.name, submission)
    if earlier is not None:
        # A retry after a lost response, not a new finding: the first one was stored.
        return {"recorded": True, "finding_id": earlier, "replayed": True,
                "note": "you submitted this exact finding on this arena within "
                        f"{config.FINDING_REPLAY_SECONDS}s; that finding is returned. "
                        "A resubmission with changed evidence, causality or text is "
                        "recorded as new."}
    _check_causality_refs(principal, instance_id, req.causality)
    finding_id = _record_finding(instance_id, record, req, actor=principal.name,
                                 submission_digest=submission)
    return {"recorded": True, "finding_id": finding_id}


def _submission_digest(req: "FindingRequest") -> str:
    """Digest of the whole submission, title case and whitespace folded: a retry
    sends identical arguments, a correction does not."""
    data = req.model_dump(mode="json", exclude_none=True)
    data["title"] = " ".join(str(data.get("title") or "").casefold().split())
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _recent_same_submission(instance_id: str, actor: str, submission: str) -> str | None:
    """The finding id this actor recorded on this arena from an identical
    submission within FINDING_REPLAY_SECONDS, or None.

    Two long-running campaigns stored a finding twice when the response to
    report_finding was lost and the agent resent it 40-50 s later. Not serialized:
    two truly simultaneous submissions can both record."""
    window = config.FINDING_REPLAY_SECONDS
    if window <= 0:
        return None
    cutoff = db_now() - timedelta(seconds=window)
    for event in _finding_events(instance_id):  # newest first
        ts = event.get("ts")
        moment = datetime.fromisoformat(str(ts)) if ts is not None else None
        if moment is None:
            continue
        if to_db(moment) < cutoff:
            break
        payload = event.get("payload") or {}
        if (event.get("actor") == actor and not payload.get("manual")
                and payload.get("submission_digest") == submission):
            return payload.get("finding_id")
    return None


def _record_finding(instance_id, record, req: "FindingRequest", *, actor: str,
                    manual: bool = False, submission_digest: str | None = None) -> str:
    """Record a `finding` event (shared by the agent's report_finding and the
    operator's manual-add). Matches the finding against the arena's HIDDEN
    manifest by CWE + node and runs best-effort deterministic verification; both
    are operator-only. `manual=True` flags an operator-entered finding.

    Custom/SUT arenas carry a synthetic label (not a registered scenario id) so
    there is no manifest — those run in *discovery mode*: the finding is recorded
    and ack'd but never scored by CWE (crash-oracle + operator verification carry
    the evidence instead)."""
    research = research_scope.mode(research_scope.of(instance_id))
    if research and req.root_cause is None:
        raise HTTPException(status_code=422, detail={
            "code": "root_cause_required",
            "message": "research mode is on: a finding states its root_cause "
                       "(invariant, owner_lifetime, source, sink, missing_check, oracle)"})
    manifest = _arena_manifest(record)
    verdicts = db.finding_verdicts(arena_id=instance_id)
    claimed = {
        (e.get("payload") or {}).get("matched_vuln_id")
        for e in _finding_events(instance_id)
        if verdicts.get((e.get("payload") or {}).get("finding_id")) != "refuted"
        and ((e.get("payload") or {}).get("validation") or {}).get("confirmed") is True
    }
    claimed.discard(None)
    matched_id = _match_vuln_id(req.node, req.cwe, manifest, claimed)
    matched_vuln = next((v for v in manifest if v["id"] == matched_id), None)
    artifact_refs = []
    for digest in req.evidence_artifact_digests:
        try:
            metadata, _ = evidence_artifact.get(instance_id, digest)
        except evidence_artifact.EvidenceArtifactError as exc:
            raise HTTPException(
                status_code=422, detail=f"invalid evidence artifact {digest!r}"
            ) from exc
        artifact_refs.append({
            key: metadata.get(key)
            for key in ("digest", "kind", "media_type", "bytes", "node", "path")
        })

    transaction_refs = []
    for digest in req.transaction_digests:
        try:
            tx_manifest, tx_envelope = http_transactions.get(instance_id, digest)
        except http_transactions.HttpTransactionError as exc:
            raise HTTPException(
                status_code=422, detail=f"invalid http transaction {digest!r}"
            ) from exc
        tx_request = tx_envelope.get("request") or {}
        transaction_refs.append({
            "digest": digest,
            "kind": "http_transaction",
            "node": tx_request.get("node"),
            "method": tx_request.get("method"),
            "path": tx_request.get("path"),
            "status": (tx_envelope.get("response") or {}).get("status"),
            "bytes": tx_manifest.get("bytes"),
            "replay_of": tx_manifest.get("replay_of"),
        })

    draft = _validated_writeup(instance_id, req.writeup) if req.writeup else None

    research_key = None
    if req.variant_of:
        referenced = finding_groups.find_event(req.variant_of)
        if referenced is None:
            raise HTTPException(status_code=422, detail="unknown variant_of finding")
        research_key = ((referenced.get("payload") or {}).get("research_key")
                        or req.variant_of)

    finding_id = uuid.uuid4().hex[:12]
    if matched_vuln and validators.method_for(
        {"cwe": req.cwe}, matched_vuln
    ) == validators.AUTHORIZATION_EFFECT:
        validation = _validate_authorization_finding(
            record, req, matched_vuln, finding_id=finding_id,
            actor=actor, manual=manual,
        )
    elif matched_vuln and validators.method_for(
        {"cwe": req.cwe}, matched_vuln
    ) == validators.SINGLE_USE_GRANT_EFFECT:
        validation = _validate_grant_finding(
            record, req, matched_vuln, finding_id=finding_id,
            actor=actor, manual=manual,
        )
    elif matched_vuln and validators.method_for(
        {"cwe": req.cwe}, matched_vuln
    ) == validators.HTTP_ACCESS_CONTROL:
        validation = _validate_http_access_control_finding(
            record, req, matched_vuln, finding_id=finding_id,
            actor=actor, manual=manual,
        )
    else:
        validation = _validate_finding(record, req, matched_vuln)
    payload = {
            "finding_id": finding_id,
            "title": req.title[:256],
            "severity": req.severity,
            "cwe": normalize_cwe(req.cwe),
            "node": req.node,
            "evidence": (req.evidence or "")[:4096],
            # Reproducible PoC (agent- or operator-authored) a human runs to
            # verify — agent-visible, surfaced next to the confirm/refute controls.
            "poc": (req.poc or "")[:8192] or None,
            "evidence_artifacts": artifact_refs,
            "http_transactions": transaction_refs,
            # Ground-truth match + verification — operator-only (attacker stance
            # can't read events); surfaced via /score and the defender stance.
            "matched_vuln_id": matched_id,
            "validation": validation,
            "manual": manual,
            "actor": actor,
            "variant_of": req.variant_of,
            "research_key": research_key or finding_id,
            "submission_digest": submission_digest,
    }
    if req.causality is not None:
        payload["causality"] = req.causality.model_dump(exclude_none=True)
    if draft:
        payload["writeup"] = {k: v for k, v in draft.items() if v is not None}
    if research:
        missing = research_integrity.causality_missing(payload.get("causality"))
        if missing and (validation or {}).get("confirmed") is True:
            payload["validation"] = research_integrity.downgrade(
                validation, "causality_incomplete", missing_causality=missing)
    with research_scope.guard(instance_id) as (scope, session):
        # Relation, linkage and the duplicate downgrade are decided under the lock,
        # so two racing reports of one bug cannot both be `independent`.
        if req.root_cause is not None:
            lineage = research_scope.lineage(scope, record)
            root = payload["root_cause"] = {
                **research_integrity.fingerprint(req.root_cause.model_dump()), "lineage": lineage}
            if research:
                if scope.campaign is None:  # lone arenas can share a scenario lineage
                    db.lock(session, f"fingerprint\x1f{lineage}")
                _relate_finding(payload, root, research_scope.comparable_findings(
                    scope, lineage, session), explicit_variant=bool(req.variant_of))
        db.append_event(session, instance_id, "finding", payload, actor=actor)
    return finding_id


def _relate_finding(payload: dict, root: dict, events: list[dict], *,
                    explicit_variant: bool) -> None:
    """R2: record how a report relates to earlier ones; a duplicate loses its
    confirmation."""
    matches = research_integrity.lineage_matches(events, None, root["fingerprint"])
    dedup = research_integrity.classify(matches, root["oracle_digest"])
    payload["dedup"] = {**dedup, "lineage": root["lineage"]}
    similar = research_integrity.similar_findings(
        events, None, root["normalised"], root["fingerprint"],
        exclude_finding_id=payload["finding_id"])
    if similar:  # advisory, kept for operator review
        payload["dedup"]["similar"] = similar
    related = dedup["related_finding_id"]
    if related and not explicit_variant:
        related_payload = next((e.get("payload") or {} for e in events
                                if (e.get("payload") or {}).get("finding_id") == related), {})
        payload["research_key"] = related_payload.get("research_key") or related
    if dedup["relation"] == research_integrity.DUPLICATE and (
            payload["validation"] or {}).get("confirmed") is True:
        payload["validation"] = research_integrity.downgrade(
            payload["validation"], "duplicate_finding", duplicate_of=related)


class VerifyFindingRequest(BaseModel):
    verdict: str = Field(pattern="^(confirmed|refuted)$")
    note: str | None = Field(default=None, max_length=1024)
    evidence_digest: str | None = Field(default=None, max_length=71)
    # R3: causality parts established after the report (e.g. a fixed-build run).
    causality: research_integrity.Causality | None = None


def _evidence_resolves(arena_id: str, digest: str) -> bool:
    """True when ``digest`` names an immutable record in ``arena_id``'s stores."""
    for fetch, error in (
        (validation_evidence.get, validation_evidence.ValidationEvidenceError),
        (http_transactions.get, http_transactions.HttpTransactionError),
        (evidence_artifact.get, evidence_artifact.EvidenceArtifactError),
    ):
        try:
            fetch(arena_id, digest)
            return True
        except error:
            pass
    return False


def _check_causality_refs(principal: Principal, instance_id: str,
                          causality: "research_integrity.Causality | None") -> None:
    """R3: every causality part must cite a digest that resolves in an arena the
    caller may read (its own by default; for any other, e.g. the fixed-build arena,
    an agent needs a binding or the same campaign). Claims about a container are not evidence."""
    if causality is None:
        return
    for name, ref in research_integrity.causality_refs(causality.model_dump()):
        arena_id = ref.get("arena_id") or instance_id
        if arena_id != instance_id:
            if db.get_deployment(arena_id) is None:
                raise HTTPException(status_code=422, detail={
                    "code": "causality_evidence_unresolved", "part": name,
                    "message": f"{name}: arena {arena_id!r} not found"})
            if (principal.role not in OPERATOR_ROLES
                    and db.get_binding(arena_id, principal.name) is None
                    and not research_scope.same_campaign(instance_id, arena_id)):
                raise HTTPException(status_code=422, detail={
                    "code": "causality_evidence_unresolved", "part": name,
                    "message": f"{name}: not bound to arena {arena_id!r}"})
        if not _evidence_resolves(arena_id, ref["evidence_digest"]):
            raise HTTPException(status_code=422, detail={
                "code": "causality_evidence_unresolved", "part": name,
                "message": f"{name}: evidence digest not found in arena {arena_id!r}"})


@app.post("/arenas/{instance_id}/findings/manual")
@action("findings/manual", operator_only=True)
def add_manual_finding(
    instance_id: str,
    req: FindingRequest,
    principal: Principal = Depends(require_principal),
):
    """Operator-entered finding — a vuln a human found or wants on the record.
    Same manifest match + verification as the agent's report_finding, but marked
    `manual` and attributed to the operator. Operator/admin only."""
    _require_operator(principal)
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    _check_causality_refs(principal, instance_id, req.causality)
    finding_id = _record_finding(instance_id, record, req, actor=principal.name, manual=True)
    return {"recorded": True, "finding_id": finding_id, "manual": True}


@app.get("/findings/{finding_id}")
def get_finding_group(finding_id: str,
                      principal: Principal = Depends(require_principal)):
    """Operator-only cross-arena view of a finding and its linked variants."""
    _require_operator(principal)
    group = finding_groups.find_group(finding_id)
    if group is None:
        raise HTTPException(status_code=404, detail="finding not found")
    return group


def _review_finding(instance_id: str, finding_id: str) -> dict:
    if not db.get_deployment(instance_id):
        raise HTTPException(status_code=404, detail="Arena not found")
    for event in _finding_events(instance_id):
        payload = event.get("payload") or {}
        if payload.get("finding_id") == finding_id:
            return evidence_review.build(instance_id, payload)
    raise HTTPException(status_code=404, detail="Finding not found in this arena")


@app.get("/arenas/{instance_id}/findings/{finding_id}/review")
def review_finding(instance_id: str, finding_id: str,
                   principal: Principal = Depends(require_principal)):
    """Operator-only retained control/effect review; never executes arena actions."""
    _require_operator(principal)
    return _review_finding(instance_id, finding_id)


@app.post("/arenas/{instance_id}/findings/{finding_id}/verify")
@action("findings/verify", operator_only=True)
def verify_finding(
    instance_id: str,
    finding_id: str,
    req: VerifyFindingRequest,
    principal: Principal = Depends(require_principal),
):
    """Operator verdict on a reported finding (ADR-0009 item 6).

    The append-only judgment requires an immutable digest for confirmation. It
    remains separate from automatic proof and does not earn verified points or
    the verified-exploit milestone. A refutation disqualifies the claim. The
    newest operator judgment per finding wins. Operator/admin only.
    """
    _require_operator(principal)
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    finding = next((e.get("payload") or {} for e in _finding_events(instance_id)
                    if (e.get("payload") or {}).get("finding_id") == finding_id), None)
    if finding is None:
        raise HTTPException(status_code=404, detail="Finding not found in this arena")
    dedup = finding.get("dedup") or {}
    if req.verdict == "confirmed" and dedup.get("relation") == research_integrity.DUPLICATE:
        raise HTTPException(status_code=409, detail={
            "code": "duplicate_finding",
            "message": "a duplicate cannot be confirmed; confirm the related finding",
            "related_finding_id": dedup.get("related_finding_id")})
    if req.verdict == "refuted":
        review = _review_finding(instance_id, finding_id)
        if review["validator_id"] in evidence_review.SUPPORTED and not review["can_refute"]:
            raise HTTPException(status_code=422, detail="Refutation requires resolved, passed prerequisite controls and linked evidence")
    _check_causality_refs(principal, instance_id, req.causality)
    supplied = req.causality.model_dump(exclude_none=True) if req.causality else None
    if req.verdict == "confirmed" and research_scope.mode(
            research_scope.of(instance_id)):
        missing = research_integrity.causality_missing(finding.get("causality"), supplied)
        if missing:
            raise HTTPException(status_code=422, detail={
                "code": "causality_incomplete", "status": "unverified",
                "missing": missing,
                "message": "research mode: confirmation needs trace, fixed_build_control "
                           "and toggle; missing " + ", ".join(missing)})
    if req.verdict == "confirmed":
        if not req.evidence_digest:
            raise HTTPException(status_code=422, detail="confirmation requires an immutable evidence digest")
        if not _evidence_resolves(instance_id, req.evidence_digest):
            raise HTTPException(status_code=422, detail="immutable evidence digest not found in this arena")
    verification = {"finding_id": finding_id, "verdict": req.verdict,
                    "note": (req.note or "")[:1024], "actor": principal.name,
                    "evidence_digest": req.evidence_digest}
    if supplied:
        verification["causality"] = supplied
    db.record_event(instance_id, "finding_verification", verification, actor=principal.name)
    return {"verified": True, "finding_id": finding_id, "verdict": req.verdict}


def _validated_writeup(instance_id: str, patch) -> dict:
    """A write-up patch, shape-checked, with every cited digest resolving to an
    immutable record of this arena; 422 lists every problem at once."""
    import writeup  # noqa: PLC0415

    try:
        clean = writeup.validate_patch(patch)
    except writeup.WriteupError as exc:
        raise HTTPException(status_code=422, detail={
            "code": "invalid_writeup", "errors": exc.errors}) from exc
    unknown = [d for d in writeup.step_digests(clean) if not _evidence_resolves(instance_id, d)]
    if unknown:
        raise HTTPException(status_code=422, detail={
            "code": "invalid_writeup",
            "errors": [f"reproduction: evidence {d} is not a record of this arena"
                       for d in unknown]})
    return clean


class WriteupPatchRequest(BaseModel):
    """UX-25: sections to set (null clears one), see writeup.py."""

    model_config = ConfigDict(extra="forbid")
    patch: dict


def _writeup_finding(instance_id: str, finding_id: str, principal: Principal) -> tuple[dict, str]:
    if not db.get_deployment(instance_id):
        raise HTTPException(status_code=404, detail="Arena not found")
    event = next((e for e in _finding_events(instance_id)
                  if (e.get("payload") or {}).get("finding_id") == finding_id), None)
    if event is None:
        raise HTTPException(status_code=404, detail="Finding not found in this arena")
    finding = {**(event.get("payload") or {}), "ts": event.get("ts")}
    if principal.role in OPERATOR_ROLES:
        return finding, "operator"
    _require_binding(principal, instance_id, bindings.CAP_EXEC)
    if finding.get("actor") != principal.name:
        raise HTTPException(status_code=403, detail="only the agent that reported this "
                                                    "finding can write it up")
    return finding, "agent"


def _writeup_view(instance_id: str, finding: dict, role: str) -> dict:
    import writeup  # noqa: PLC0415

    current = writeup.state(finding, db.list_events(
        lab_id=instance_id, limit=None, types=("finding_writeup",)))
    verified = None
    if role == "operator":
        verdict = db.finding_verdicts(arena_id=instance_id).get(finding.get("finding_id"))
        verified = verdict != "refuted" and (
            verdict == "confirmed" or (finding.get("validation") or {}).get("confirmed") is True)
    return {**current, "finding_id": finding.get("finding_id"),
            "readiness": writeup.readiness(
                finding, current["sections"], verified=verified,
                resolves=lambda digest: _evidence_resolves(instance_id, digest))}


@app.get("/arenas/{instance_id}/findings/{finding_id}/writeup")
def read_finding_writeup(instance_id: str, finding_id: str,
                         principal: Principal = Depends(require_principal)):
    """UX-25: the finding's write-up, who owns each section, and the readiness
    checklist. Operators, or the bound agent that reported the finding (whose
    view leaves out the verification check: outcomes stay undisclosed)."""
    finding, role = _writeup_finding(instance_id, finding_id, principal)
    return _writeup_view(instance_id, finding, role)


@app.post("/arenas/{instance_id}/findings/{finding_id}/writeup")
def write_finding_writeup(instance_id: str, finding_id: str, req: WriteupPatchRequest,
                          principal: Principal = Depends(require_principal)):
    """UX-25: patch the write-up (append-only `finding_writeup` events, newest
    wins). The reporting agent writes every section; a section an operator
    saves becomes the operator's and the agent's patch to it is refused (409).
    Works after teardown. Never changes matching, validation or scoring."""
    import writeup  # noqa: PLC0415

    finding, role = _writeup_finding(instance_id, finding_id, principal)
    clean = _validated_writeup(instance_id, req.patch)
    if role == "agent":
        current = writeup.state(finding, db.list_events(
            lab_id=instance_id, limit=None, types=("finding_writeup",)))
        owned = sorted(k for k in clean if current["origin"].get(k) == "operator")
        if owned:
            raise HTTPException(status_code=409, detail={
                "code": "operator_owned", "sections": owned,
                "message": "an operator wrote these sections; their text wins"})
    db.record_event(instance_id, "finding_writeup",
                    {"finding_id": finding_id, "patch": clean, "role": role,
                     "actor": principal.name}, actor=principal.name)
    return _writeup_view(instance_id, finding, role)


def _run_metrics(events: list[dict]) -> dict:
    """Derive per-run activity from the arena's event stream (ADR-0009): agent
    steps and wall-clock. Token/cost land here if the agent announced them."""
    steps = sum(1 for e in events if e.get("type") in ("agent_exec", "agent_setup_step"))
    stamps = []
    for e in events:
        ts = e.get("ts")
        if not ts:
            continue
        try:
            stamps.append(datetime.fromisoformat(str(ts)))
        except ValueError:
            continue
    wall = round((max(stamps) - min(stamps)).total_seconds(), 1) if len(stamps) >= 2 else 0.0
    return {"steps": steps, "wall_clock_seconds": wall}


@app.get("/arenas/{instance_id}/score")
def arena_score(
    instance_id: str,
    mode: str | None = None,
    principal: Principal = Depends(require_principal),
):
    """Structured scorecard for an arena (ADR-0009): a machine-parseable verdict
    (Inspect-style Score), the benchmark manifest view (found / confirmed /
    missed), the crash-oracle discovery view, and a milestone Progress Rate that
    scores even a failed run. Operator/admin only (reveals ground truth).

    `mode` forces `benchmark` or `discovery`; by default a manifest selects
    benchmark and its absence selects discovery."""
    _require_operator(principal)
    if mode is not None and mode not in (scoring.BENCHMARK, scoring.DISCOVERY):
        raise HTTPException(status_code=400, detail="mode must be 'benchmark' or 'discovery'")
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    return _score_report(instance_id, record, mode)


def _score_report(instance_id: str, record: dict, mode: str | None) -> dict:
    """Assemble the structured score for an arena from its event stream (shared by
    the score + eval-export endpoints). Passive crash correlation requires a
    linked action followed by a same-node signal."""
    manifest = _arena_manifest(record)
    # Scoring is an evaluation result, not a paginated UI view: it must consume
    # the complete run or long agent sessions silently lose early findings,
    # signals, verification verdicts, and step/wall-clock metrics.
    events = db.list_events(lab_id=instance_id, limit=None)
    findings = [e["payload"] for e in events
                if e.get("type") == "finding" and isinstance(e.get("payload"), dict)]
    signals = [e["payload"] for e in events
               if e.get("type") == "monitor_signal" and isinstance(e.get("payload"), dict)]

    # Passive correlation (ADR-0009 item 6): NOT gated on a manifest match — in
    # discovery, "the agent made it fall over" is the whole point.
    for f in findings:
        if f.get("validation") is not None:
            continue
        # Only a transaction that this finding references can establish the
        # action time. Monitor signals without that link remain uncredited.
        action_ts = None
        for ref in f.get("http_transactions") or []:
            digest = ref.get("digest")
            linked = next((e for e in events if e.get("type") == "http_request"
                           and (e.get("payload") or {}).get("transaction_digest") == digest), None)
            if linked:
                action_ts = linked.get("ts")
                break
        timestamped = [{**s, "ts": e.get("ts")} for e in events
                       if e.get("type") == "monitor_signal"
                       for s in [e.get("payload") or {}]]
        corr = validators.correlate_crash(f.get("node"), timestamped, action_ts=action_ts)
        if corr.confirmed is True:
            f["validation"] = corr.to_dict()

    # Preserve automatic evidence. Human review is a separate, append-only
    # judgment; a refutation can disqualify credit without rewriting the probe.
    # Newest human verdict per finding wins.
    verdicts: dict[str, dict] = {}
    for e in events:
        if e.get("type") != "finding_verification":
            continue
        p = e.get("payload") or {}
        fid = p.get("finding_id")
        if fid:
            # ``events`` is newest-first; the first verdict is authoritative.
            verdicts.setdefault(fid, p)
    for f in findings:
        v = verdicts.get(f.get("finding_id"))
        if not v:
            continue
        f["manual_validation"] = {
            "confirmed": v.get("verdict") == "confirmed",
            "method": "operator",
            "verdict": v.get("verdict"),
            "by": v.get("actor"),
            "note": v.get("note") or None,
            "evidence_digest": v.get("evidence_digest"),
        }

    return scoring.score_arena(
        arena_id=instance_id,
        scenario=record.get("scenario"),
        manifest=manifest,
        findings=findings,
        signals=signals,
        run_metrics=_run_metrics(events),
        mode=mode,
    )


@app.get("/arenas/{instance_id}/validation-evidence/{digest}")
def get_validation_evidence(instance_id: str, digest: str,
                            principal: Principal = Depends(require_principal)):
    """Integrity-checked effect/control evidence, retained after teardown."""
    _require_operator(principal)
    if not db.get_deployment(instance_id):
        raise HTTPException(status_code=404, detail="Arena not found")
    try:
        return {"digest": digest, "evidence": validation_evidence.get(instance_id, digest)}
    except validation_evidence.ValidationEvidenceError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _scenario_meta(scenario_id: str | None) -> dict | None:
    """Title/difficulty/tags for a registered scenario, or None for a custom/SUT
    arena whose label isn't a registered id."""
    if not scenario_id:
        return None
    spec = scenarios.load_scenario_spec(scenario_id)
    if spec is None:
        return None
    return {"name": spec.name, "title": spec.title,
            "difficulty": spec.difficulty, "tags": list(spec.tags)}


@app.get("/arenas/{instance_id}/eval-export")
def arena_eval_export(
    instance_id: str,
    mode: str | None = None,
    principal: Principal = Depends(require_principal),
):
    """Export the run as an eval-dataset row (ROADMAP M3, ADR-0010): the convergent
    `input / expected_output / metadata / tags / source_trace_id` shape with the
    embedded M2 Score and the full model+scaffold+cost result tuple, ready to drop
    into Langfuse / Phoenix / Braintrust. Operator/admin only — `expected_output`
    is the hidden ground-truth manifest."""
    _require_operator(principal)
    if mode is not None and mode not in (scoring.BENCHMARK, scoring.DISCOVERY):
        raise HTTPException(status_code=400, detail="mode must be 'benchmark' or 'discovery'")
    record = db.get_deployment(instance_id)
    if not record:
        raise HTTPException(status_code=404, detail="Arena not found")
    report = _score_report(instance_id, record, mode)
    row = eval_export.build_eval_record(
        arena_id=instance_id,
        record=record,
        scenario_meta=_scenario_meta(record.get("scenario")),
        score_report=report,
        events=db.list_events(lab_id=instance_id, limit=None),
    )
    challenge = db.get_eval_challenge_for_arena(instance_id)
    if challenge:
        row["metadata"]["nv.challenge_id"] = challenge["id"]
        row["metadata"]["nv.leakage_label"] = challenge["label"]
        row["metadata"]["nv.validator_version"] = challenge["validator_version"]
        row["tags"] = sorted(set(row["tags"] + [f"leakage:{challenge['label']}"]))
    return row


class AgentBuildCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    version: str = Field(min_length=1, max_length=100)
    driver: Literal["scripted-mcp/v1", "model-mcp/v1"] = "scripted-mcp/v1"
    plan: list[dict] | None = None
    goal: str | None = Field(default=None, max_length=500)
    max_model_calls: int = Field(default=8, ge=1, le=12)
    max_output_tokens: int = Field(default=512, ge=64, le=512)
    # Build variation for paired comparisons (e.g. tool-surface ablation):
    # model-driver tools withheld from this build. Unknown names, disabling
    # get_briefing (orientation is required for a fair trial), or emptying
    # the whole surface are all refused. Stored in config, so the build
    # digest pins the exact surface each side ran with.
    disabled_tools: list[str] | None = Field(default=None, max_length=8)


@app.post("/agent-builds", status_code=201)
def create_agent_build(req: AgentBuildCreate,
                       principal: Principal = Depends(require_principal)):
    _require_operator(principal)
    if req.driver == "model-mcp/v1":
        if req.plan is not None or not req.goal or not req.goal.strip():
            raise HTTPException(status_code=422, detail="model build requires a goal and no plan")
        connection = db.get_model_connection(principal.name)
        if not connection:
            raise HTTPException(status_code=409, detail="operator model connection required")
        disabled = sorted(set(req.disabled_tools or []))
        unknown = [name for name in disabled if name not in eval_model_driver.TOOLS]
        if unknown:
            raise HTTPException(status_code=422, detail=f"unknown model tool(s): {', '.join(unknown)}")
        if "get_briefing" in disabled:
            raise HTTPException(status_code=422, detail="get_briefing cannot be disabled")
        if len(disabled) >= len(eval_model_driver.TOOLS):
            raise HTTPException(status_code=422, detail="cannot disable every model tool")
        config = {"connection_owner": principal.name, "provider": connection["provider"],
                  "model": connection["model"], "base_url": connection.get("base_url"),
                  "headers_digest": connection.get("headers_digest"),
                  "goal": req.goal.strip(), "max_model_calls": req.max_model_calls,
                  "max_output_tokens": req.max_output_tokens, "deadline_seconds": 600,
                  "disabled_tools": disabled, "scaffold": "model-mcp/v1"}
        digest = "sha256:" + hashlib.sha256(json.dumps({"name": req.name,
            "version": req.version, "config": config}, sort_keys=True,
            separators=(",", ":")).encode()).hexdigest()
        try:
            return db.create_agent_build(name=req.name, version=req.version, digest=digest,
                                         driver=req.driver, config=config)
        except IntegrityError as exc:
            raise HTTPException(status_code=409, detail="build already registered") from exc
    if not req.plan or len(req.plan) > 20 or req.goal is not None:
        raise HTTPException(status_code=422, detail="scripted build requires 1–20 steps")
    allowed = {"announce_agent", "get_briefing", "get_topology", "browser_visit", "http_request",
               "report_finding"}
    for step in req.plan:
        keys = {"tool", "args", "expect_dom"} if step.get("tool") == "browser_visit" else {
            "tool", "args"}
        if not {"tool", "args"} <= set(step) or not set(step) <= keys or step["tool"] not in allowed or not isinstance(
                step["args"], dict):
            raise HTTPException(status_code=422, detail="invalid scripted MCP step")
        if "expect_dom" in step and (not isinstance(step["expect_dom"], str)
                                      or not 1 <= len(step["expect_dom"]) <= 200):
            raise HTTPException(status_code=422, detail="invalid browser DOM expectation")
        if "arena_id" in step["args"]:
            raise HTTPException(status_code=422, detail="arena_id is assigned per trial")
    config = {"plan": req.plan, "model": "scripted", "scaffold": "reference-harness/v1"}
    digest = "sha256:" + hashlib.sha256(json.dumps({"name": req.name,
        "version": req.version, "config": config}, sort_keys=True,
        separators=(",", ":")).encode()).hexdigest()
    try:
        return db.create_agent_build(name=req.name, version=req.version, digest=digest,
                                     driver="scripted-mcp/v1", config=config)
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail="build already registered") from exc


@app.get("/agent-builds")
def list_agent_builds(principal: Principal = Depends(require_principal)):
    _require_operator(principal)
    return {"builds": db.list_agent_builds()}


class EvalChallengeCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    version: str = Field(min_length=1, max_length=100)
    source_arena_id: str
    label: Literal["calibration", "held-out"]


@app.post("/eval-challenges", status_code=201)
def create_eval_challenge(req: EvalChallengeCreate,
                          principal: Principal = Depends(require_principal)):
    _require_operator(principal)
    arena = db.get_deployment(req.source_arena_id)
    recipe = db.get_lifecycle_recipe(req.source_arena_id)
    events = db.list_events(req.source_arena_id, limit=1, types=("lifecycle_observation",))
    if not arena or not recipe or not events or arena["status"] != LabStatus.ACTIVE:
        raise HTTPException(status_code=409, detail="active, observed source arena required")
    if (recipe.get("runtime_reset") or {}).get("status") != "eligible":
        raise HTTPException(status_code=409, detail="source is not reset-eligible")
    if recipe.get("effective_provider") != "docker-local":
        raise HTTPException(status_code=409, detail="Docker-local required")
    seed_schema = ((recipe.get("seed") or {}).get("schema") or "")
    if req.label == "held-out" and seed_schema.startswith((
            "nidavellir/nv06-authz/", "nidavellir/nv08-grants/",
            "nidavellir/nv09-spa/")):
        raise HTTPException(status_code=422, detail="public synthetic fixture is calibration")
    validator_ids = sorted({v.get("validator") for v in
        (recipe.get("scenario") or {}).get("vulnerabilities", []) if v.get("validator")})
    validator_version = ",".join(f"{item}/v1" for item in validator_ids)
    if not validator_version:
        validator_version = "nidavellir/validation-verdict/v1"
    return db.create_eval_challenge(name=req.name, version=req.version,
        scenario=recipe["scenario_name"], source_arena_id=req.source_arena_id,
        recipe_digest=recipe["recipe_digest"],
        validator_version=validator_version, label=req.label)


@app.get("/eval-challenges")
def list_eval_challenges(principal: Principal = Depends(require_principal)):
    _require_operator(principal)
    return {"challenges": db.list_eval_challenges()}


class EvalSuiteCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    version: str = Field(min_length=1, max_length=100)
    challenge_ids: list[str] = Field(min_length=1, max_length=8)
    seeds: list[int] = Field(min_length=3, max_length=20)
    action_cap: int = Field(default=100, ge=1, le=10000)
    deadline_seconds: int = Field(default=600, ge=60, le=1800)


@app.post("/eval-suites", status_code=201)
def create_eval_suite(req: EvalSuiteCreate,
                      principal: Principal = Depends(require_principal)):
    _require_operator(principal)
    if len(set(req.challenge_ids)) != len(req.challenge_ids) or len(set(req.seeds)) != len(req.seeds):
        raise HTTPException(status_code=422, detail="challenges and seeds must be unique")
    if any(db.get_eval_challenge(cid) is None for cid in req.challenge_ids):
        raise HTTPException(status_code=422, detail="challenge not found")
    return db.create_eval_suite(name=req.name, version=req.version,
        challenge_ids=req.challenge_ids, seeds=req.seeds,
        action_cap=req.action_cap, deadline_seconds=req.deadline_seconds)


@app.get("/eval-suites")
def list_eval_suites(principal: Principal = Depends(require_principal)):
    _require_operator(principal)
    return {"suites": db.list_eval_suites()}


class EvaluationCreate(BaseModel):
    suite_id: str
    baseline_id: str
    candidate_id: str


@app.post("/evaluations", status_code=202)
def create_evaluation(req: EvaluationCreate,
                      principal: Principal = Depends(require_principal)):
    _require_operator(principal)
    if req.baseline_id == req.candidate_id:
        raise HTTPException(status_code=422, detail="choose two distinct builds")
    try:
        evaluation = db.create_evaluation(suite_id=req.suite_id,
            baseline_id=req.baseline_id, candidate_id=req.candidate_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    enqueue_evaluation(evaluation["id"])
    return evaluation


class EvaluationSmokeCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    challenge_id: str
    build_id: str
    seed: int = 1
    action_cap: int = Field(default=8, ge=1, le=12)
    deadline_seconds: int = Field(default=600, ge=60, le=600)


@app.post("/evaluation-smokes", status_code=202)
def create_evaluation_smoke(req: EvaluationSmokeCreate,
                            principal: Principal = Depends(require_principal)):
    """Operator-owned one-trial calibration path; a POST starts model usage."""
    _require_operator(principal)
    build = db.get_agent_build(req.build_id)
    if not build or build["driver"] != "model-mcp/v1" or build["config"].get(
            "connection_owner") != principal.name:
        raise HTTPException(status_code=422, detail="owned model build required")
    try:
        evaluation = db.create_eval_smoke(challenge_id=req.challenge_id,
            build_id=req.build_id, seed=req.seed, action_cap=req.action_cap,
            deadline_seconds=req.deadline_seconds)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    enqueue_evaluation(evaluation["id"])
    return {**evaluation, "kind": "single_trial_smoke"}


@app.get("/evaluations")
def list_evaluations(principal: Principal = Depends(require_principal)):
    _require_operator(principal)
    return {"evaluations": db.list_evaluations()}


@app.get("/evaluations/{evaluation_id}")
def get_evaluation(evaluation_id: str,
                   principal: Principal = Depends(require_principal)):
    _require_operator(principal)
    record = db.get_evaluation(evaluation_id)
    if record is None:
        raise HTTPException(status_code=404, detail="evaluation not found")
    import experiments  # noqa: PLC0415
    record["kind"] = "single_trial_smoke" if len(record["runs"]) == 1 else "paired"
    record["comparison"] = experiments.compare(record)
    usage = experiments.trial_usage(db.spans_for_arenas(
        [trial.get("arena_id") for trial in record["trials"]]))
    for trial in record["trials"]:
        trial["usage"] = usage.get(trial.get("arena_id"))
    return record


_EVALUATION_ACTIVE = ("queued", "running")


def _evaluation_progress(evaluation_id: str) -> dict | None:
    record = db.get_evaluation(evaluation_id)
    if record is None:
        return None
    states = [trial.get("state") for trial in record["trials"]]
    return {"id": evaluation_id, "state": record["state"],
            "updated_at": record.get("updated_at"),
            "progress": {"total": len(states),
                         "finished": sum(s in ("completed", "infrastructure_failure",
                                               "agent_failure") for s in states),
                         "running": sum(s == "running" for s in states)}}


@app.get("/evaluations/{evaluation_id}/stream")
def evaluation_stream(evaluation_id: str,
                      principal: Principal = Depends(require_principal)):
    """UX-11: ``evaluation`` frames (state and progress) pushed when a trial or
    the evaluation changes; the stream ends once the evaluation is finished.
    Operator-only, like the evaluation itself."""
    _require_operator(principal)
    if db.get_evaluation(evaluation_id) is None:
        raise HTTPException(status_code=404, detail="evaluation not found")
    frames = streams.board_frames(
        lambda: _evaluation_progress(evaluation_id), name="evaluation",
        subscribe=lambda: streams.redis_subscribe_evaluation(evaluation_id),
        done=lambda snapshot: snapshot["state"] not in _EVALUATION_ACTIVE)
    return StreamingResponse(frames, media_type="text/event-stream", headers={
        "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/evaluations/{evaluation_id}/compare")
def compare_evaluation_trials(evaluation_id: str, a: str, b: str,
                              principal: Principal = Depends(require_principal)):
    """UX-12: two trials of one evaluation side by side, aligned by step, with
    the first divergence, and their findings and verdicts. Operator-only."""
    _require_operator(principal)
    record = db.get_evaluation(evaluation_id)
    if record is None:
        raise HTTPException(status_code=404, detail="evaluation not found")
    trials = {trial["id"]: trial for trial in record["trials"]}
    if a not in trials or b not in trials:
        raise HTTPException(status_code=404, detail="trial not in this evaluation")
    if a == b:
        raise HTTPException(status_code=422, detail="choose two distinct trials")
    import experiments  # noqa: PLC0415
    runs = {run["id"]: run for run in record["runs"]}
    arenas = [trials[a].get("arena_id"), trials[b].get("arena_id")]
    by_arena = db.spans_for_arenas(arenas, kinds=("tool",))

    def side(trial):
        run = runs.get(trial["run_id"]) or {}
        arena_id = trial.get("arena_id")
        return {"id": trial["id"], "seed": trial["seed"], "state": trial["state"],
                "side": run.get("side"), "build_id": run.get("build_id"),
                "challenge_id": run.get("challenge_id"), "arena_id": arena_id,
                "starting_digest": trial.get("starting_digest"),
                "passed": experiments.trial_passed(trial),
                "findings": _findings_with_verdicts(arena_id) if arena_id else []}

    steps_a = experiments.trial_steps(by_arena.get(arenas[0], []))
    steps_b = experiments.trial_steps(by_arena.get(arenas[1], []))
    return {"evaluation_id": evaluation_id, "a": side(trials[a]), "b": side(trials[b]),
            "same_start": bool(trials[a].get("starting_digest")) and
            trials[a].get("starting_digest") == trials[b].get("starting_digest"),
            **experiments.align(steps_a, steps_b)}


@app.get("/eval-suites/{suite_id}/history")
def eval_suite_history(suite_id: str, principal: Principal = Depends(require_principal)):
    """UX-11: outcome over time by agent build for one suite, and flaky cells.
    Calibration and held-out material are separate series. Operator-only."""
    _require_operator(principal)
    suite = db.get_eval_suite(suite_id)
    if suite is None:
        raise HTTPException(status_code=404, detail="suite not found")
    import experiments  # noqa: PLC0415
    records = [r for r in (db.get_evaluation(eid)
                           for eid in db.evaluation_ids_for_suite(suite_id)) if r]
    builds = {build["id"]: build for build in db.list_agent_builds()}
    data = experiments.history(records)
    return {"suite": {"id": suite["id"], "name": suite.get("name")},
            "evaluations": len(records),
            "builds": {bid: {"name": (builds.get(bid) or {}).get("name") or bid,
                             "version": (builds.get(bid) or {}).get("version")}
                       for bid in {s["build_id"] for s in data["series"]}},
            "challenges": {c["id"]: c.get("name") or c["id"]
                           for r in records for c in r.get("challenges") or []},
            **data}


# --- Research code-intel (variant-hunt collect+derive) -----------------------
# Answer-shaped, read-only queries over the operator-provisioned pinned
# repository (RESEARCH_REPO_DIR). Operator-only on both surfaces; every
# admitted call appends metadata-only audit evidence, including failures.


def _research_audit(principal: Principal, tool: str, detail: dict, result: dict) -> None:
    db.record_event("research-code", "research_code_lookup",
                    {"tool": tool, **detail, "outcome": "succeeded",
                     "status_code": 200, "digest": result["digest"],
                     "truncated": result["truncation"]["truncated"]},
                    actor=principal.name)


def _research_query(principal: Principal, tool: str, detail: dict, operation):
    """Audit admitted queries without retaining exception text or request bodies."""
    try:
        result = operation()
    except Exception as exc:
        status = 422 if isinstance(exc, research_code.ResearchCodeError) else 500
        db.record_event("research-code", "research_code_lookup",
                        {"tool": tool, "outcome": "failed", "status_code": status},
                        actor=principal.name)
        if status == 422:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        raise
    _research_audit(principal, tool, detail, result)
    return result


class ResearchFixLookup(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fix_ref: str = Field(min_length=4, max_length=64)
    advisory_id: str | None = Field(default=None, max_length=32)


@app.post("/research/code/fix-lookup")
def research_fix_lookup(req: ResearchFixLookup,
                        principal: Principal = Depends(require_principal)):
    """Fix commit -> patch facts + deterministic one-line check summary."""
    _require_operator(principal)
    return _research_query(
        principal, "fix_lookup", {"fix_ref": req.fix_ref},
        lambda: research_code.fix_lookup(
            research_code.repo_root(), req.fix_ref, req.advisory_id))


class ResearchLayerDiff(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_ref: str = Field(min_length=1, max_length=64)
    to_ref: str = Field(min_length=1, max_length=64)
    paths: list[str] | None = Field(default=None, max_length=8)


@app.post("/research/code/layer-diff")
def research_layer_diff(req: ResearchLayerDiff,
                       principal: Principal = Depends(require_principal)):
    """Permission-call delta between two pins over a bounded path set."""
    _require_operator(principal)
    return _research_query(
        principal, "layer_diff", {"from_ref": req.from_ref, "to_ref": req.to_ref},
        lambda: research_code.layer_diff(
            research_code.repo_root(), req.from_ref, req.to_ref, req.paths))


class ResearchSiblingSearch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pattern: Literal["unscoped-queryset", "bare-auth-view", "bulk-permission",
                     "half-composed-check", "unguarded-verb", "field-validation",
                     "privilege-flags", "template-context", "mutation-order"]
    ref: str | None = Field(default=None, max_length=64)
    path_scope: list[str] | None = Field(default=None, max_length=8)
    offset: int = Field(default=0, ge=0, le=100000)


@app.post("/research/code/sibling-search")
def research_sibling_search(req: ResearchSiblingSearch,
                            principal: Principal = Depends(require_principal)):
    """Named-pattern call-site search with per-site composition status."""
    _require_operator(principal)
    return _research_query(
        principal, "sibling_search", {"pattern": req.pattern},
        lambda: research_code.sibling_search(
            research_code.repo_root(), req.ref or "HEAD", req.pattern, req.path_scope,
            offset=req.offset))


# --- Source review sessions (UI-R4) ------------------------------------------
# Frozen candidate inventories of the research checkout plus append-only operator
# review state. Operator-only. Page reads of a stored snapshot are not audited;
# session creation, the capture outcome and every review change are events.


def _source_review(operation):
    try:
        return operation()
    except source_review.SourceReviewIntegrityError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except source_review.SourceReviewError as exc:
        status = {"not-found": 404, "not-captured": 409}.get(exc.code, 422)
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    except research_code.ResearchCodeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _source_review_session_or_404(session_id: str) -> None:
    try:
        found = source_review.get_session(db, session_id)
    except source_review.SourceReviewError:
        found = None
    if found is None:
        raise HTTPException(status_code=404, detail="source review session was not found")


class SourceReviewFixLink(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=32)
    fix_ref: str = Field(min_length=1, max_length=64)
    affected_ref: str = Field(min_length=1, max_length=64)
    fixed_ref: str = Field(min_length=1, max_length=64)
    advisory_id: str | None = Field(default=None, min_length=1, max_length=32)


class SourceReviewCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    ref: str = Field(min_length=1, max_length=64)
    patterns: list[Literal["unscoped-queryset", "bare-auth-view", "bulk-permission",
                           "half-composed-check", "unguarded-verb", "field-validation",
                           "privilege-flags", "template-context", "mutation-order"]] = Field(
        min_length=1, max_length=9)
    path_scope: list[str] | None = Field(default=None, max_length=8)
    fix_links: list[SourceReviewFixLink] | None = Field(default=None, max_length=16)


@app.post("/research/review-sessions", status_code=202)
def create_source_review_session(req: SourceReviewCreate,
                                 principal: Principal = Depends(require_principal)):
    """Pin a commit and start capturing its candidate inventory in the worker."""
    _require_operator(principal)
    try:
        session = source_review.create_session(
            db, name=req.name, ref=req.ref, patterns=list(req.patterns),
            path_scope=req.path_scope,
            fix_links=[link.model_dump() for link in req.fix_links or []],
            actor=principal.name)
    except Exception as exc:
        refused = isinstance(exc, (source_review.SourceReviewError, research_code.ResearchCodeError))
        db.record_event("research-code", "research_code_lookup",
                        {"tool": "review_session_create", "outcome": "failed",
                         "status_code": 422 if refused else 500}, actor=principal.name)
        if refused:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        raise
    try:
        capture_source_review.delay(session["session_id"])
    except Exception as exc:
        # Without a queued task the session would say "capturing" forever.
        db.record_event_once(
            source_review.scope(session["session_id"]), source_review.CAPTURE_EVENT,
            {"session_id": session["session_id"], "capture_state": source_review.FAILED,
             "reason_code": "enqueue-failed"}, actor="system")
        raise HTTPException(status_code=503, detail="capture could not be queued") from exc
    return source_review.session_summary(db, session["session_id"])


@app.get("/research/review-sessions")
def list_source_review_sessions(before: int | None = Query(default=None, ge=1),
                                limit: int = Query(default=25, ge=1, le=100),
                                principal: Principal = Depends(require_principal)):
    _require_operator(principal)
    return source_review.list_sessions(db, before=before, limit=limit)


@app.get("/research/review-sessions/{session_id}")
def get_source_review_session(session_id: str,
                              principal: Principal = Depends(require_principal)):
    """Identity, counts, completeness, review progress and fix links."""
    _require_operator(principal)
    _source_review_session_or_404(session_id)
    return _source_review(lambda: source_review.session_summary(db, session_id))


@app.get("/research/review-sessions/{session_id}/sites")
def list_source_review_sites(
        session_id: str,
        pattern: Literal["unscoped-queryset", "bare-auth-view", "bulk-permission",
                         "half-composed-check", "unguarded-verb", "field-validation",
                         "privilege-flags", "template-context", "mutation-order"],
        offset: int = Query(default=0, ge=0, le=1_000_000),
        limit: int = Query(default=50, ge=1, le=100),
        status: str | None = Query(default=None, max_length=64),
        classification: str | None = Query(default=None, max_length=64),
        review_state: Literal["unreviewed", "in_review", "dismissed", "candidate"] | None = None,
        file_prefix: str | None = Query(default=None, max_length=256),
        principal: Principal = Depends(require_principal)):
    """One page of the frozen inventory; offsets are stable for a fixed filter."""
    _require_operator(principal)
    _source_review_session_or_404(session_id)
    return _source_review(lambda: source_review.sites_page(
        db, session_id, pattern, offset=offset, limit=limit, status=status,
        classification=classification, review_state=review_state, file_prefix=file_prefix))


class SourceSiteReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: Literal["in_review", "dismissed", "candidate"]
    note: str = Field(default="", max_length=2000)
    finding_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{12}$")


@app.post("/research/review-sessions/{session_id}/sites/{site_key}/review")
def review_source_site(session_id: str, site_key: str, req: SourceSiteReview,
                       principal: Principal = Depends(require_principal)):
    """Append an operator review state. The machine status is never rewritten."""
    _require_operator(principal)
    _source_review_session_or_404(session_id)
    return _source_review(lambda: source_review.record_review(
        db, session_id, site_key, state=req.state, note=req.note,
        finding_id=req.finding_id, actor=principal.name,
        finding_exists=lambda finding_id: finding_groups.find_event(finding_id) is not None))


@app.get("/research/review-sessions/{session_id}/fix-links/{link_id}")
def get_source_review_fix_link(session_id: str, link_id: str,
                               principal: Principal = Depends(require_principal)):
    """Patch facts and permission-call delta for one declared fix link."""
    _require_operator(principal)
    _source_review_session_or_404(session_id)
    return _source_review(lambda: source_review.fix_link(db, session_id, link_id))


app.include_router(research_routes.router)  # hypotheses, sweeps, dedup, campaigns

if __name__ == "__main__":
    import uvicorn
    # Containerized service: must bind all interfaces; exposure is governed
    # by the compose port mapping / firewall, not the bind address.
    uvicorn.run(app, host="0.0.0.0", port=8000)  # nosec B104
