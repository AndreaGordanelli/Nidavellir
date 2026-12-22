"""
Research integrity layer (work order 2026-11-18, phase 2).

Makes the *record* enforce the research method instead of trusting the agent
to follow it. Pure logic only: the API layer owns authorization, persistence
(append-only audit events, serialized by ``research_scope.guard``) and the
``research_mode`` opt-in of a campaign or lone arena (ADR-0021). Nothing here changes
behaviour where the operator has not switched research mode on.

R1 — hypothesis contract: a probe in research mode must cite a registered,
     still-open hypothesis whose declared ``probe_budget`` is not spent.
R2 — root-cause fingerprint: a finding in research mode states its root cause;
     the normalised fingerprint links it to earlier findings of the same
     lineage as ``duplicate``/``variant``/``independent``, and a duplicate can
     never be confirmed.
R3 — causality gate: in research mode a finding is confirmed only when its
     record cites a trace, a fixed-build (or guard) control and the single
     toggle, each backed by an immutable evidence digest.
R4 — saturation ledger: coverage, hypotheses and sweeps per arena; two
     consecutive zero-yield sweeps at >= 80% planned coverage shelve the arena's
     research (not its infrastructure) until an operator names a reopen trigger.
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

# --- events -------------------------------------------------------------------

MODE_EVENT = "research_mode"
HYPOTHESIS_REGISTERED = "hypothesis_registered"
HYPOTHESIS_TESTED = "hypothesis_tested"
HYPOTHESIS_PROBE = "hypothesis_probe"


class ResearchRefused(Exception):
    """A typed refusal; the API maps it to ``status`` with ``{code, message}``."""

    def __init__(self, code: str, message: str, status: int = 409, **extra):
        super().__init__(message)
        self.code = code
        self.status = status
        self.extra = extra

    def detail(self) -> dict:
        return {"code": self.code, "message": str(self), **self.extra}


# --- R1: hypothesis contract ----------------------------------------------------

HYPOTHESIS_SCHEMA = "nidavellir.hypothesis.v1"
SOURCES = ("fix-diff", "primitive", "history", "invariant", "fuzz", "paper")
OUTCOMES = ("supported", "refuted", "inconclusive")
MAX_PROBE_BUDGET = 500

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1024)]


class SourceSink(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: Text
    sink: Text


class HypothesisContract(BaseModel):
    """One falsifiable research hypothesis. Every field is required: a contract
    that cannot say how it would be disproved (``negative_control``), when to
    stop (``stop_condition``, ``probe_budget``) or what it duplicates
    (``dedup_key``) is not registered."""

    model_config = ConfigDict(extra="forbid", title="Nidavellir research hypothesis")

    id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$",
                    description="Caller-chosen id, unique per campaign")
    source: Literal[SOURCES]  # type: ignore[valid-type]
    provenance: Text = Field(description="Commit, advisory or citation the idea comes from")
    preconditions: list[Text] = Field(min_length=1, max_length=20,
                                      description="State/rights the trigger needs; "
                                                  "state 'none' explicitly")
    invariant: Text = Field(description="The property the target is supposed to keep")
    source_sink: SourceSink
    expected_observable: Text = Field(description="What the probe should observe if true")
    negative_control: Text = Field(description="The observation that would refute it")
    dedup_key: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1,
                                                max_length=256)]
    probe_budget: int = Field(ge=1, le=MAX_PROBE_BUDGET)
    stop_condition: Text


REQUIRED_FIELDS = tuple(HypothesisContract.model_fields)


def hypothesis_json_schema() -> dict:
    return {"$id": HYPOTHESIS_SCHEMA, **HypothesisContract.model_json_schema()}


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def contract_digest(contract: dict) -> str:
    return "sha256:" + hashlib.sha256(_canonical(contract)).hexdigest()


def validate_contract(raw) -> dict:
    """Return the normalised contract or raise ``ResearchRefused`` (422) naming
    every missing field first, then every malformed one."""
    if not isinstance(raw, dict):
        raise ResearchRefused("invalid_hypothesis", "a hypothesis contract is a JSON object",
                              status=422, missing=list(REQUIRED_FIELDS), errors=[])
    missing = [name for name in REQUIRED_FIELDS if raw.get(name) is None]
    try:
        contract = HypothesisContract.model_validate(raw)
    except ValidationError as exc:
        errors = [{"field": ".".join(str(part) for part in item["loc"]), "message": item["msg"]}
                  for item in exc.errors(include_input=False, include_context=False,
                                         include_url=False)
                  if not (len(item["loc"]) == 1 and item["loc"][0] in missing)]
        message = ("missing required field(s): " + ", ".join(missing) if missing
                   else "invalid field(s): " + ", ".join(e["field"] for e in errors))
        raise ResearchRefused("invalid_hypothesis", message, status=422,
                              missing=missing, errors=errors) from exc
    return contract.model_dump()


def require_probe_allowed(view: dict | None, hypothesis_id: str) -> dict:
    """The probe gate: the cited hypothesis exists, is open and has budget."""
    if view is None:
        raise ResearchRefused("unknown_hypothesis",
                              f"hypothesis {hypothesis_id!r} is not registered here; "
                              "POST /arenas/{id}/hypotheses first", status=404)
    if view["status"] != "open":
        raise ResearchRefused("hypothesis_closed",
                              f"hypothesis {hypothesis_id!r} is already tested "
                              f"({view['outcome']}); register a new one")
    if view["probes_used"] >= view["probe_budget"]:
        raise ResearchRefused("probe_budget_exhausted",
                              f"hypothesis {hypothesis_id!r} spent its probe_budget of "
                              f"{view['probe_budget']}; mark it tested or register a new one",
                              status=429)
    return view


# --- R2: root-cause fingerprint -------------------------------------------------

FINGERPRINT_VERSION = "rcfp1"
ROOT_CAUSE_PARTS = ("invariant", "owner_lifetime", "source", "sink", "missing_check")
DUPLICATE, VARIANT, INDEPENDENT = "duplicate", "variant", "independent"

Part = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]


class RootCause(BaseModel):
    """What is wrong, independent of how the finding was titled or which build
    showed it. ``oracle`` is the observable behaviour that proves it."""

    model_config = ConfigDict(extra="forbid")

    invariant: Part
    owner_lifetime: Part
    source: Part
    sink: Part
    missing_check: Part
    oracle: Part


# Build-specific noise that must not split one root cause into many: source
# line references, memory addresses and dotted version numbers.
_LINE_REF = re.compile(r":\d+(?::\d+)?\b|#L\d+\b|\bline\s+\d+\b", re.IGNORECASE)
_HEX_ADDR = re.compile(r"\b0x[0-9a-fA-F]+\b")
_VERSION = re.compile(r"\bv?\d+(?:\.\d+)+(?:[-+][0-9A-Za-z.]+)?\b")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_NON_WORD = re.compile(r"[\W_]+")


def normalise_part(text: str) -> str:
    """Canonical form of one root-cause part: NFKC, build noise removed,
    camelCase/snake_case/kebab-case split into words, case-folded, punctuation
    collapsed. ``readResource``, ``read_resource`` and ``Read-Resource`` agree."""
    text = unicodedata.normalize("NFKC", text)
    for noise in (_LINE_REF, _HEX_ADDR, _VERSION):
        text = noise.sub(" ", text)
    text = _CAMEL.sub(" ", text).casefold()
    return " ".join(_NON_WORD.sub(" ", text).split())


def fingerprint(root_cause: dict) -> dict:
    """Normalise, then hash. The human-readable parts are kept alongside."""
    normalised = {name: normalise_part(root_cause[name]) for name in ROOT_CAUSE_PARTS}
    # Hash the token stream without separators: whether a writer split
    # ``cmsobject`` into words or not must not change the root cause.
    key = "\x1f".join(normalised[name].replace(" ", "") for name in ROOT_CAUSE_PARTS)
    oracle = normalise_part(root_cause["oracle"])
    return {
        "fingerprint": f"{FINGERPRINT_VERSION}:" + hashlib.sha256(key.encode()).hexdigest(),
        "oracle_digest": "sha256:" + hashlib.sha256(oracle.replace(" ", "").encode()).hexdigest(),
        "normalised": {**normalised, "oracle": oracle},
        "parts": {name: root_cause[name] for name in (*ROOT_CAUSE_PARTS, "oracle")},
    }


def lineage_matches(finding_events: list[dict], lineage: str | None, fp: str,
                    exclude_finding_id: str | None = None) -> list[dict]:
    """Earlier findings with fingerprint ``fp``, oldest first. ``lineage`` None: the
    events are already the ones to compare with (a campaign's)."""
    matches = []
    for event in reversed(finding_events):
        payload = event.get("payload") or {}
        root = payload.get("root_cause") or {}
        if (lineage in (None, root.get("lineage")) and root.get("fingerprint") == fp
                and payload.get("finding_id") != exclude_finding_id):
            matches.append({"finding_id": payload.get("finding_id"),
                            "arena_id": event.get("lab_id"),
                            "oracle_digest": root.get("oracle_digest"),
                            "reported_at": event.get("ts")})
    return matches


# Near-match candidates. The fingerprint is exact, so a root cause written in
# different words is `independent` even when it is the same bug family. Measured on
# two long-running campaigns (102 findings, 2,650 pairs): unrelated pairs have a
# median mean-part similarity of 0.04-0.06 and a 95th percentile of 0.11-0.17,
# while pairs the agent itself linked with `variant_of` scored 0.23-0.42. Advisory
# only: the relation above stays exact, and nothing is linked automatically.
SIMILAR_PARTS = ("invariant", "source", "sink", "missing_check")
SIMILAR_THRESHOLD = 0.2
SIMILAR_LIMIT = 5
_SIMILAR_STOP = frozenset(
    "the and for with not are any from that this via must may only its can has have "
    "when which into does was were but all".split())


def _tokens(text: str) -> frozenset[str]:
    return frozenset(w for w in (text or "").split() if len(w) > 2 and w not in _SIMILAR_STOP)


def similarity(left: dict, right: dict) -> dict:
    """Token Jaccard per normalised root-cause part and their mean."""
    parts = {}
    for name in SIMILAR_PARTS:
        a, b = _tokens(left.get(name, "")), _tokens(right.get(name, ""))
        parts[name] = round(len(a & b) / len(a | b), 3) if (a | b) else 0.0
    return {"score": round(sum(parts.values()) / len(SIMILAR_PARTS), 3), "parts": parts}


def similar_findings(finding_events: list[dict], lineage: str | None, normalised: dict,
                     fingerprint: str, exclude_finding_id: str | None = None,
                     threshold: float = SIMILAR_THRESHOLD,
                     limit: int = SIMILAR_LIMIT) -> list[dict]:
    """Earlier findings of ``lineage`` whose root cause reads like this one but
    does not share its fingerprint, best first (ids and scores only)."""
    scored = []
    for event in finding_events:
        payload = event.get("payload") or {}
        root = payload.get("root_cause") or {}
        if (not root or lineage not in (None, root.get("lineage"))
                or root.get("fingerprint") == fingerprint
                or payload.get("finding_id") in (None, exclude_finding_id)):
            continue
        result = similarity(normalised, root.get("normalised") or {})
        if result["score"] >= threshold:
            scored.append({"finding_id": payload.get("finding_id"),
                           "arena_id": event.get("lab_id"), **result})
    scored.sort(key=lambda item: (-item["score"], str(item["finding_id"])))
    return scored[:limit]


def classify(matches: list[dict], oracle_digest: str) -> dict:
    """``duplicate``: same root cause and same behaviour oracle; ``variant``:
    same root cause, different oracle; ``independent``: no earlier match. The
    related finding is the oldest match of the winning relation."""
    same_oracle = [m for m in matches if m["oracle_digest"] == oracle_digest]
    if same_oracle:
        return {"relation": DUPLICATE, "related_finding_id": same_oracle[0]["finding_id"]}
    if matches:
        return {"relation": VARIANT, "related_finding_id": matches[0]["finding_id"]}
    return {"relation": INDEPENDENT, "related_finding_id": None}


def match_view(match: dict, oracle_digest: str) -> dict:
    return {"finding_id": match["finding_id"], "arena_id": match["arena_id"],
            "reported_at": match["reported_at"],
            "relation": DUPLICATE if match["oracle_digest"] == oracle_digest else VARIANT}


# --- R3: causality gate -----------------------------------------------------------

CAUSALITY_PARTS = ("trace", "fixed_build_control", "toggle")

Digest = Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]


class EvidenceRef(BaseModel):
    """A causality claim backed by an immutable record: an HTTP transaction,
    evidence artifact or validation observation of ``arena_id`` (default: the
    finding's own arena). A description without a resolvable digest is not
    evidence."""

    model_config = ConfigDict(extra="forbid")

    summary: Text
    evidence_digest: Digest
    arena_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9-]{1,64}$")


class TraceClaim(EvidenceRef):
    """Instrumented path proving the claimed source reaches the claimed sink."""


class FixedBuildControl(EvidenceRef):
    """The same trigger failing on the fixed build, or — where no fix exists —
    a documented feature/guard toggle that removes the effect."""

    kind: Literal["fixed_build", "guard_toggle"]
    build: Part = Field(description="fixed commit/version, or the guard's name")


class ToggleClaim(EvidenceRef):
    """The single control that, when flipped, removes the effect."""

    control: Part


class Causality(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trace: TraceClaim | None = None
    fixed_build_control: FixedBuildControl | None = None
    toggle: ToggleClaim | None = None


def causality_refs(causality: dict | None) -> list[tuple[str, dict]]:
    return [(name, (causality or {})[name]) for name in CAUSALITY_PARTS
            if (causality or {}).get(name)]


def causality_missing(*claims: dict | None) -> list[str]:
    """Parts absent from every supplied claim set (finding + verification)."""
    return [name for name in CAUSALITY_PARTS
            if not any((claim or {}).get(name) for claim in claims)]


def downgrade(validation: dict | None, reason_code: str, **extra) -> dict:
    """An automatic confirmation the integrity layer will not accept."""
    return {**(validation or {}), "confirmed": False, "verdict": "unverified",
            "reason_code": reason_code, **extra}


# --- R4: saturation ledger ----------------------------------------------------------

SWEEP_EVENT = "research_sweep"
SHELVED_EVENT = "research_shelved"
REOPENED_EVENT = "research_reopened"
LEDGER_EVENT_TYPES = (SWEEP_EVENT, SHELVED_EVENT, REOPENED_EVENT)
REOPEN_TRIGGERS = ("new_commit", "new_cve", "new_primitive", "new_configuration", "new_model")
SHELVE_MIN_COVERAGE = 0.8
SHELVE_ZERO_STREAK = 2
MAX_LEDGER_SWEEPS = 20
FINDING_EVENT = "finding"
YIELD_EVENT_TYPES = LEDGER_EVENT_TYPES + (FINDING_EVENT,)
MAX_COUNTED_FINDINGS = 1000

Surface = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]


class Sweep(BaseModel):
    """One pass over the arena: where the ideas came from, how many new
    (non-duplicate) findings it yielded, and which surfaces it planned/reviewed."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    source: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,31}$")
    # Optional and advisory: the recorded yield is derived from the arena's
    # findings (``derive_yield``); a reported value is kept as ``reported_yield``.
    yield_: int | None = Field(default=None, alias="yield", ge=0, le=10000)
    surfaces_planned: list[Surface] = Field(default_factory=list, max_length=200)
    surfaces_reviewed: list[Surface] = Field(default_factory=list, max_length=200)
    note: str | None = Field(default=None, max_length=1024)


def derive_yield(events: list[dict]) -> list[str]:
    """Finding ids this sweep yields, oldest first, from the arena's newest-first
    sweep and finding events: every finding no earlier sweep counted, except R2
    duplicates. Findings without a dedup relation (no root cause, research mode
    off) count, so a sweep that found something can never shelve the arena.

    Earlier sweeps carry the ids they counted, so a finding whose event id was
    allocated before a sweep but committed after it is counted by the next sweep
    instead of falling between windows. A sweep recorded before yields were
    derived has no ids; findings older than it are treated as counted."""
    counted: set[str] = set()
    legacy_floor = 0
    for event in events:
        if event.get("type") != SWEEP_EVENT:
            continue
        payload = event.get("payload") or {}
        if "counted_findings" in payload:
            counted.update(payload["counted_findings"] or [])
        else:
            legacy_floor = max(legacy_floor, event.get("id") or 0)
    found: list[str] = []
    for event in reversed(events):
        payload = event.get("payload") or {}
        finding_id = payload.get("finding_id")
        if (event.get("type") != FINDING_EVENT or not finding_id or finding_id in counted
                or (event.get("id") or 0) < legacy_floor
                or (payload.get("dedup") or {}).get("relation") == DUPLICATE):
            continue
        found.append(finding_id)
    return found


def sweep_payload(sweep: dict, events: list[dict]) -> dict:
    """The recorded sweep: ``yield`` derived from findings, the sweeper's own
    count kept as ``reported_yield`` with ``yield_disagrees`` when it differs."""
    found = derive_yield(events)
    reported = sweep.get("yield")
    payload = {key: value for key, value in sweep.items() if key != "yield"}
    payload.update({"yield": len(found), "yield_source": "derived",
                    "counted_findings": found[:MAX_COUNTED_FINDINGS]})
    if reported is not None:
        payload["reported_yield"] = reported
        payload["yield_disagrees"] = reported != len(found)
    return payload


def _surface(name: str) -> str:
    return " ".join(str(name).split()).casefold()


def ledger(events: list[dict]) -> dict:
    """The saturation ledger from newest-first ledger events. Coverage is
    cumulative; the zero-yield streak restarts when the research is reopened. A
    shelved scope takes no sweep, so one recorded after a shelving came from an arena
    that was not yet in this campaign: research went on, and the scope is active."""
    planned: set[str] = set()
    reviewed: set[str] = set()
    sweeps: list[dict] = []
    streak = 0
    status, shelved, reopened = "active", None, None
    for event in reversed(events):
        payload = event.get("payload") or {}
        kind = event.get("type")
        if kind == SWEEP_EVENT:
            planned.update(_surface(s) for s in payload.get("surfaces_planned") or [])
            reviewed.update(_surface(s) for s in payload.get("surfaces_reviewed") or [])
            entry = {"source": payload.get("source"), "yield": payload.get("yield"),
                     "actor": event.get("actor"), "ts": event.get("ts")}
            if payload.get("yield_disagrees"):
                entry["reported_yield"] = payload.get("reported_yield")
            sweeps.append(entry)
            streak = streak + 1 if payload.get("yield") == 0 else 0
            status = "active"
        elif kind == SHELVED_EVENT:
            status, shelved = "shelved", {**payload, "ts": event.get("ts")}
        elif kind == REOPENED_EVENT:
            status, streak = "active", 0
            reopened = {**payload, "actor": event.get("actor"), "ts": event.get("ts")}
    covered = len(reviewed & planned)
    return {
        "status": status,
        "coverage": {"planned": len(planned), "reviewed": covered,
                     "ratio": round(covered / len(planned), 4) if planned else 0.0},
        "sweep_count": len(sweeps),
        "sweeps": sweeps[-MAX_LEDGER_SWEEPS:],
        "zero_yield_streak": streak,
        "shelved": shelved if status == "shelved" else None,
        "last_reopened": reopened,
        "reopen_on": list(REOPEN_TRIGGERS),
    }


def should_shelve(state: dict) -> bool:
    return (state["status"] == "active"
            and state["zero_yield_streak"] >= SHELVE_ZERO_STREAK
            and state["coverage"]["ratio"] >= SHELVE_MIN_COVERAGE)


def shelve_payload(state: dict) -> dict:
    pct = int(state["coverage"]["ratio"] * 100)
    return {"reason": f"{state['zero_yield_streak']} consecutive zero-yield sweeps at "
                      f"{pct}% planned coverage",
            "coverage": state["coverage"], "zero_yield_streak": state["zero_yield_streak"],
            "reopen_on": list(REOPEN_TRIGGERS)}


def require_not_shelved(events: list[dict]) -> None:
    state = ledger(events)
    if state["status"] == "shelved":
        raise ResearchRefused(
            "research_shelved",
            "this research is shelved as saturated (" + state["shelved"]["reason"] + "); an "
            "operator reopens it on a new commit, CVE, primitive, configuration or model",
            reopen_on=list(REOPEN_TRIGGERS))
