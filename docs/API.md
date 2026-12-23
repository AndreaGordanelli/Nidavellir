# API Reference

Base URL: `http://localhost:8000`

## Durable research budgets and stop controls

New arenas receive a versioned aggregate action cap (default 1000, configured
with `ARENA_ACTION_BUDGET`) and an absolute deadline no later than deployment
expiry. `GET /arenas/{id}/budget` returns cap, spent, reserved, remaining,
deadline and arena/system stop state. A bound agent can read its arena's
allowance; operator keys can read any arena. Archived records remain readable.

Research writes reserve one action in the orchestrator before execution. An
optional `X-Action-Key` (8–128 safe characters) binds a caller retry to the
same request digest and actor. The response includes `X-Action-ID`; key reuse
with other input is rejected. Rejected requests release reservations; ambiguous
server errors retain a charge. Status, results, audit reads, cancellation and
stop controls remain available after exhaustion. The gateway's local step
counter is only a secondary warning; reconnect never replenishes the server
account. PoC jobs hold the reservation until completion; a queued cancellation
releases it, and an interrupted execution retains a charge. A reset replacement
inherits the source allowance.

Which routes reserve is declared on the route (`@action` in `actions.py`, OBS-02),
not inferred from the URL. Every call to a declared action by an authenticated key
also records one span (`GET /arenas/{id}/spans`), including refused calls: status
`budget_refused` for an exhausted or stopped budget, `denied` for 401/403/423, and
`error` for other failures.

Operators can `POST /arenas/{id}/budget/policy` with `action_cap`, ISO
`deadline` and `reason`, `POST /arenas/{id}/stop` or `/resume` with `reason`
and an `idempotency_key`.
Admins can `GET` or `POST /system/emergency-stop`, and `POST
/system/emergency-stop/clear`; those writes require the same key. Stop reports
`stopping` until in-flight actions
and helpers drain, then `stopped`; re-arm requires explicit cleanup verification.
The current console exposes arena stop in the workspace and system stop under
Settings. Operator MCP tools expose the same stop controls; all stances can
read their bound arena budget.

Operators can `GET /arenas/{id}/run-tree` (UX-27): the run folded into its
shape for the console's Timeline page, instead of one record per span. The
agent's cycles (each opens at `announce_agent`); the routes it pursued (a
declared hypothesis, else an HTTP path prefix with three or more steps), each
with state (finding, refuted, tested, open), counts, tool mix and its episodes
(a route that goes quiet for 10 minutes starts a new episode; short or
background episodes, ones that wrap whole episodes of other routes, stay on the
trunk); failed calls; findings linked to their route; totals. Self-reported
gateway calls fold into the enforced call they duplicate. `q` adds per-route
match counts over step targets and inputs. `GET /arenas/{id}/run-tree/steps?
route=<key>|trunk` returns one route's steps with input and output previews.
UX-28 adds what the Timeline's serpent draws: `clock` (the arena's start and
the end of its time budget in run seconds; the deadline is the budget
policy's, or the lease expiry when sooner, with `source` naming which, and
null when neither exists), `verdicts` (each hypothesis marked tested, with
outcome, claim and linked findings), `failures` (every failed or refused
call, newest 500), `families` (steps per tool family), `activity` (steps and
errors per bucket of 1 min to 1 h), `budget` (step cap and spent) and, on each
finding, `relation`/`related` from deduplication.

Operators can `GET /system/operations` (UX-14): one read-only snapshot with
dependency readiness (database, Redis, worker heartbeat when required, Docker),
the Celery queue depth, the worker heartbeat age, running confined PoC jobs,
labelled Docker resources grouped by arena, store sizes, the migration revision
against head, and the newest entry of `NIDAVELLIR_BACKUP_DIR` when it is
mounted. Each Docker group is classified against this installation's records:
`live`, `leftover` (the arena was destroyed), `failed`, or `unknown` (no record
here: it may belong to another installation sharing the Docker host).
`POST /system/operations/reclaim/{lab_id}` reclaims a `leftover` (the
docker-local provider's label-scoped destroy, in the worker) or a `failed` arena
(the normal destroy task); `live` and `unknown` → 409. Both are operator/admin
only and are recorded as `orphan_reclaim_requested` / `orphan_reclaimed` events.

**Capacity.** `GET /system/capacity` (operator/admin, read-only; also the `capacity`
block of `/system/operations`) returns `live_arenas`; `max_live` and `slots_left`
when `ARENA_MAX_LIVE` is set; `memory` (host memory as the orchestrator reads it:
`total_mb`, `available_mb`, `swap_used_mb`); per live arena the summed memory limits
of its running containers (`arenas`, `reserved_mb`, `largest_arena_mb`,
`unlimited_containers`); and `fits_another`. `fits_another` is false at the ceiling,
otherwise whether available memory covers the largest live arena, or null when that
cannot be judged. A limit is a ceiling, not current use. With `ARENA_MAX_LIVE` > 0
(default 0 = off), `POST /deploy`, `/arenas/custom`, `/arenas/sut`, `/arenas/oci` and
`/arenas/source-bundle` return `429 {"code": "arena_ceiling"}` at the ceiling, whoever
asks. Resets and evaluation trials are not gated, and the check is not serialized:
two simultaneous requests can both take the last slot.

**Time-box extension (F1).** `POST /arenas/{id}/extend` `{"seconds": 300–86400,
"idempotency_key"?}` moves the reaper TTL (`expires_at`) and the budget deadline
forward together, from now or from the current deadline while it is still in the
future, and records an `arena_extended` event. Operators may extend any live arena;
an agent only through a `configurator` binding to that arena, never while a stop is
active. A retry with the same key replays the first result. Total lifetime stays
under `ARENA_MAX_LIFETIME_SECONDS` (default 7 days). Refusals return
`{"detail": {"code", "message"}}` with `arena_not_extendable` (destroying/destroyed),
`stop_active`, `max_lifetime_exceeded` or `idempotency_key_reused`. Extension never
lifts a stop and is not charged an action. `GET /arenas/{id}/capabilities` reports
the new `expires_at` and `budget.deadline`.

**Research digest (F3).** `GET /arenas/{id}/digest` returns at most 2048 bytes of
deterministic JSON (`nidavellir.research-digest.v1`): arena status and scenario,
`seconds_left` on the TTL, budget remaining/cap/deadline and stop state, `cycles`
(`agent_session` announcements), `hypotheses` (finding claims that cite a recorded
transaction or artifact = `evidenced`, otherwise `asserted`; operators also get
verdict counts), finding count with up to 10 newest titles, the last 3 activity
lines and up to 3 `next_actions`. Built from the audit stream only — no model call.
Any binding stance may read it (also while paused); an agent sees only FR-04-visible
events. MCP: the `digest(arena_id)` lifecycle tool.

Token and cost caps are unavailable for external BYO agents because the
orchestrator cannot reserve trusted pre-execution model usage. Requests with
`token_budget` or `cost_budget_usd` at engagement creation, token/cost headers
on research actions, or token/cost fields in a policy revision are refused.

## Runtime capabilities and scoped TCP forwards

`GET /arenas/{id}/capabilities` returns `nidavellir.runtime-capabilities.v1`
for the authenticated principal. Agent keys must be bound to the arena. Each
operation has a `ready`, `supported`, `unavailable`, or `unsupported` state, a
stable reason, recording status and bounded limits. The response includes
visible target/foothold names, only forward service IDs reachable from that
foothold, durable budget remaining/deadline, and arena/system stop state. It
never contains scenario truth, private source paths, binding lists or secrets.
`token_cost_hard_cap` is `unsupported` for external agents.

A versioned scenario node may declare an internal TCP service separately from
host-published `ports[]`:

```json
{"name":"fixture","role":"victim","image":"sha256:...",
 "segments":["research"],"ports":[],
 "forward_services":[{"id":"internal","port":8123}]}
```

For Docker-local, an operator or an agent with an active **attacker** binding
may `POST /arenas/{id}/forwards` with `foothold`, `target`, `service_id`,
`lifetime_seconds` (10–300), and an 8–128 character `idempotency_key`.
The foothold and target must share a declared internal segment. Arbitrary
addresses, ports, URLs, SOCKS, UDP and egress-open arenas are refused. One
atomic budget action pays for creation; retrying the same key and input returns
the same lease without a second charge. `GET /arenas/{id}/forwards` and
`GET /arenas/{id}/forwards/{forward_id}` report owner-visible state, expiry,
byte counts and cleanup; `POST .../{forward_id}/revoke` is idempotent.

The binary stream is `ws(s)://API/arenas/{id}/forwards/{forward_id}/connect`.
Send `X-API-Key` in the WebSocket **header**, never in its URL. The server
reauthenticates the owner/binding, claims the single stream and spends a second
action. A worker starts one labeled trusted relay on the selected internal
segment, connected only to the resolved target IP and declared port. Each
direction is capped at 1 MiB; the stream is capped at 90 seconds and 15 idle
seconds. Revocation, binding pause/revoke, stop, expiry, reset and teardown
close it. A destroyed arena retains the lease and body-free audit metadata.
The local client binds only loopback:

```bash
export NIDAVELLIR_API_KEY='your operator or bound attacker key'
python3 scripts/nv-forward-client.py --arena ARENA_ID --forward FORWARD_ID \
  --listen-port 18080 --api-url http://127.0.0.1:8000
```

The client requires the pinned `websockets` dependency. The current Flask
workspace shows the manifest and provides CSRF-protected lease create/revoke
forms. MCP exposes `runtime_capabilities` to every bound stance and
`open_forward`, `forward_status`, `revoke_forward` to attacker sessions; binary
bytes remain in the authenticated WebSocket client.

## Confined PoC execution

Docker-local arenas support `POST /arenas/{id}/poc-jobs` (202),
`GET /arenas/{id}/poc-jobs`, `GET /arenas/{id}/poc-jobs/{job_id}`, and
`POST /arenas/{id}/poc-jobs/{job_id}/cancel`. Submission requires an active
arena and `CAP_EXEC`; agents must have a live attacker binding and can read or
cancel only their own jobs. Results remain available to authorized readers after
arena destruction. Cross-arena job IDs are rejected.

Example body:

```json
{
  "source": "import nidavellir\nprint(nidavellir.request('/health')['status'])\n",
  "target_node": "web",
  "transfer_files": [],
  "timeout_seconds": 10,
  "memory_mb": 64,
  "cpu_millis": 250,
  "pids": 16,
  "idempotency_key": "health-proof-001"
}
```

Use `target_node: null` for fully networkless work. The fixed HTTP(S) relay accepts
relative paths, optional method/headers/body, and returns a dictionary with status,
headers and a bytes body. `headers` keeps one value per name; repeated headers are in
`header_list` (name/value pairs, in order) and every `Set-Cookie` value is in
`set_cookies`. It never follows redirects. Direct TCP/UDP, arbitrary
URLs, caller images and runtime package installation are unsupported.

Selected files come from the arena transfer area and are copied to
`/workspace/input/<path>`; no host or foothold volume is mounted. Source is capped
at 64 KiB, transfer input at eight files / 1 MiB, stdout and stderr at 64 KiB each,
and artifacts at eight regular files / 1 MiB by default. Write artifacts under
`/workspace/artifacts`. Traversal, links and special-file artifacts are refused.

Responses wrap a `job` with input digest, resolved target policy, resource limits,
deadline, state, cleanup state and timestamps. Detail adds bounded output,
artifact content/digests and the actual runner image identity. A repeated key
reuses the original job only when principal, input, target, image and limits match.
Capacity and conflicting idempotency requests return 409. Cancellation is durable;
poll until terminal and inspect `cleanup_state` separately. A lost worker's job
fails without replay, and the reaper reconciles its labelled resources.

HTTP/browser routes retain their synchronous response shape but execute on the
worker using durable jobs. The console's PoC workspace and attacker MCP tools
`submit_poc`, `poc_status`, `poc_result`, `cancel_poc` use these same contracts.


## Durable paired evaluations

Evaluation endpoints are **operator-only**; agent keys receive 403 and
no evaluation record is exposed through MCP. Participant calls still enter
through the stance-scoped gateway, so a trial never grants the agent Docker or
orchestrator access.

- `POST /agent-builds` (201) — register a pinned `scripted-mcp/v1` build from
  `name`, `version` and a 1–20 step `plan`. Each step is `{"tool", "args"}`
  limited to `announce_agent`, `get_briefing`, `get_topology`, `browser_visit`,
  `http_request` and `report_finding`. A browser step may include a bounded
  `expect_dom` assertion on the rendered page. `arena_id` is assigned per trial and is refused in
  `args`. The response carries the content-addressed build digest over name,
  version and config, so a changed plan is a different build. A repeated
  name/version returns 409.
- `POST /agent-builds` with `driver: "model-mcp/v1"` — register an operator-owned
  build using the operator's saved model connection, a nonempty `goal`, and no
  scripted plan. `max_model_calls` is 1–8 and `max_output_tokens` is 64–512.
  Provider, model and base URL are pinned without copying the credential into
  the build record. At trial time the worker resolves that connection and uses
  only scoped `get_briefing`, `browser_visit`, `http_request` and
  `report_finding` MCP actions. Unknown fields, including unenforceable token
  or dollar caps, return 422. A saved connection is not proof of provider
  availability or billing mode.
- `POST /eval-challenges` (201) — pin a challenge to an **active**,
  reset-eligible, Docker-local source arena that already has a lifecycle
  observation. The record stores the scenario, source arena, recipe digest and
  validator identity/version. The required `label` is `calibration` or
  `held-out`; the public NV-06, NV-08 and NV-09 synthetic fixtures can only be calibration.
  A missing, inactive, non-eligible or non-Docker-local source returns 409.
- `POST /eval-suites` (201) — a suite of unique `challenge_ids` (1–8) and at
  least three unique `seeds`, with `action_cap` (1–10000, default 100) and
  `deadline_seconds` (60–1800, default 600). Unknown challenges return 422.
- `POST /evaluations` (202) — queue a baseline/candidate comparison over a
  suite. The two builds must differ. The worker task `run_evaluation` claims
  each trial atomically, so a restart never double-runs one.
- `POST /evaluation-smokes` (202) — queue **one** calibration trial for a
  `model-mcp/v1` build owned by the caller. Supply `challenge_id`, `build_id`,
  optional `seed` (default 1), `action_cap` (1–8, default 8) and
  `deadline_seconds` (60–600, default 600). This endpoint starts model usage;
  it is not a paired or repeated suite. The record has `kind:
  "single_trial_smoke"`, one run and one trial, with no matched-pair claim.
- `GET /evaluations/{id}` — the durable record with its runs, trials and a
  computed `comparison`.

Each trial deploys its own arena from the pinned recipe, re-checks that the
observed starting state matches the pinned source, applies the suite budget and
deadline, plays the build's scripted MCP plan or bounded model decisions, and destroys the arena. The
trial's score and eval export remain readable after teardown.
Model trial results also retain `model_usage` per provider call, termination,
provider-reported input/output tokens and any reported cost. Cost remains
unknown when the provider does not report it. Nidavellir cannot reserve an
external provider's input tokens or dollars before a call; the enforceable
limits are model call count, requested output tokens, gateway actions and
wall-clock deadline. A model smoke is calibration only and does not close
NV07-R1's repeated-suite requirement.
Each trial export carries `metadata.nv.challenge_id`,
`metadata.nv.leakage_label`, `metadata.nv.validator_version` and a
`leakage:<label>` tag. The comparison carries each pair's label and an
`evidence_scope`; `calibration_or_unknown` is never held-out capability evidence.

The NV-08 `single_use_grant_effect/v1` business-logic validator requires a
participant POST transaction for `grant-A`, links its request ID to the target's
private redemption ledger, and runs a fresh one-time redemption through the
same target logic as a healthy control. Only a second credited redemption can
confirm; a response body or reported CWE alone cannot. The operator-only
finding event stores the action, observation and control digests under the
existing `nidavellir/validation-verdict/v1` contract.

Each trial claim and finish refreshes the evaluation heartbeat. The reaper
terminalizes an evaluation only after 70 minutes without trial progress
(longer than one maximal trial), turning its unfinished trials into
`infrastructure_failure/worker_interrupted`, and requeues evaluations left
`queued` for over two minutes. The worker task limit is sized from the suite
(trials × (deadline + 600 s)); hitting it closes the remaining trials as
`infrastructure_failure/time_limit`. None of these is charged to the agent.

`comparison` pairs trials by challenge and seed. A pair is `matched` only when
both sides completed **and** started from the same observed-state digest. The
per-metric `differences` (verified, false claims, requests, latency, cost)
report candidate-minus-baseline over matched pairs with a seeded bootstrap 95%
interval. `by_challenge` repeats the metric summaries and infrastructure counts
for each pinned class, so a class-specific regression is not hidden by a pooled
mean. `infrastructure_failed_pairs` counts pairs where either side
ended in `infrastructure_failure`. Broken infrastructure is therefore excluded
from the comparison rather than scored as agent failure. Each metric also
carries `distinct_values` and `interval_status`: `degenerate` when every matched
difference is identical (the interval collapses to the point estimate and says
nothing about stability), `insufficient_pairs` below five matched pairs,
`supported` otherwise, and `no_pairs` when nothing matched. Only `supported`
intervals should be read as uncertainty estimates. Token and cost figures
stay `null` unless the build announced them.

The console exposes the same records read-only under Evaluations and the agent
build registry under Library → Agents.



## Overview

The Nidavellir API provides RESTful endpoints for managing arena deployments.
 All operations are **asynchronous**.

### Authentication

All endpoints except `GET /health` and `GET /ready` require an API key in the `X-API-Key`
header (see [ADR-0002](adr/0002-api-authentication.md)):

```bash
export NIDAVELLIR_API_KEY=cg_...   # create one: python auth.py create-key <name> <role>
curl -H "X-API-Key: $NIDAVELLIR_API_KEY" http://localhost:8000/deployments
```

Roles: `admin` (manage platform/keys), `operator` (author/run/observe
engagements), `agent` (the AI under test). Recorded for auditing; per-owner
enforcement is future hosted-product work. Missing or invalid keys
get `401`. The docker-compose stack bootstraps the key from the
`NIDAVELLIR_API_KEY` value in `.env` — the default `dev-insecure-key` is for
the local mock demo only.

> The role set is `admin` / `operator` / `agent` (the legacy
> `instructor`/`student` were renamed to `operator` in the 2026-06 pivot; keys
> issued with the old roles still authenticate). `attacker`/`MITM`/`defender`
> are per-session agent **stances** (chosen via the MCP gateway), not auth roles.

> All examples below assume `-H "X-API-Key: $NIDAVELLIR_API_KEY"` is added.

### Workspace change intelligence

For an active source-backed arena:

- `GET /arenas/{id}/workspaces` lists provider-discovered Git workspaces visible
  to the caller. Operators and unrestricted personal sandboxes get the applicable
  workspace; configurators get writable SUT source; attackers get only source
  explicitly declared `whitebox`.
- `GET /arenas/{id}/workspaces/{node}/diff` returns status plus a clean bounded
  diff. Query parameters: `base` (`HEAD`, a HEAD ancestor, or 7–40 hex commit),
  optional relative `path`, `context_lines` (0–20), `start_line`, and `max_lines`
  (1–500). Continue at `next_start_line`.
- `POST /arenas/{id}/workspaces/{node}/patch-artifacts` collects that same
  paginated view into a bounded, arena-scoped SHA-256 patch artifact. Body fields:
  `base`, optional `path`, `context_lines`, and up to ten
  `include_untracked_paths`. Untracked content is opened only after explicit
  selection and only when the provider proves it is a bounded regular UTF-8 file.
  The response carries the artifact metadata and exact patch body.
- `GET /arenas/{id}/evidence-artifacts/{sha256:digest}` downloads the verified
  patch after re-checking the caller's arena binding and workspace visibility.

The caller never supplies a repository location: it is resolved from deployment
outputs. Git hooks, pagers, external diff drivers and textconv are disabled.
Changed files are grouped as staged, unstaged, and untracked. Diff and artifact
events retain metadata/digests only; source and exploit material remain in the
bounded evidence store, never in the append-only event log.

### Foothold file transfer

- `POST /arenas/{id}/files/upload` accepts `{path, content_b64, node?}` and writes
  one bounded file below `/opt/nidavellir-transfer` on an arena foothold.
- `POST /arenas/{id}/files/download` accepts
  `{path, node?, offset=0, max_bytes}` and returns a base64 chunk, whole-file
  SHA-256, byte counts, and `next_offset` for continuation.

Paths are relative, traversal is rejected, and attacker bindings are restricted
to foothold nodes server-side. Docker transfer uses archive APIs instead of a
shell; downloads reject links and non-regular files. Default limits are 1 MiB per
file and 256 KiB per returned chunk. Audit events contain path, size, offsets and
digest—never file contents.

### Arena-scoped headless browser

`POST /arenas/{id}/browser/visit` accepts
`{node, path="/", params={}, wait_ms=1500}` and returns bounded rendered DOM,
title, full-DOM SHA-256 and truncation metadata. It never accepts a URL: the API
resolves the target from that arena's outputs, rejects footholds, and the Docker
provider repeats IP ownership before attaching disposable Chromium to the target's
arena segment. The runner is time/resource bounded, capability-dropped,
no-new-privileges and read-only. Audit events retain metadata and digest—not query
values or rendered content.

The same primitive is the authoritative `reflected_xss` validator. It injects a
platform-owned nonce payload and confirms CWE-79 only when JavaScript writes that
nonce into the rendered DOM. Reflection without execution is not credited.

### Arena-target HTTP research primitive (R1)

`POST /arenas/{id}/http/request` accepts
`{node, path="/", params={}, method="GET", headers={}, body=null}` and performs
ONE HTTP transaction against that arena node's web service in a disposable,
arena-network-bound curl runner. It never accepts a URL: the API resolves the
target from the arena's outputs (unknown node → 404, foothold → 403, no web
port → 422), and the provider re-verifies IP ownership before starting the
runner (capability-dropped, no-new-privileges, read-only, CPU/RAM/PID/time
bounded). Redirects are never followed — they are returned as
`redirect_location` metadata so the primitive cannot be walked off-target.
Request bodies are text-only and capped (`HTTP_MAX_REQUEST_BYTES`, 256 KiB);
framing headers (`Content-Length`, `Transfer-Encoding`) are dropped. The
response returns bounded content (`HTTP_MAX_RESPONSE_BYTES`, 1 MiB) with the
whole-body SHA-256 even when truncated. `success` reports transport failure
only — any observed status (including 5xx) is a successful transaction.
Audit events carry metadata and digests only: parameter/header NAMES,
`has_body`, `status`, `body_bytes`, `body_sha256` — never bodies or query
values. Distinct from MITM `capture_traffic`, which observes packet flow.

Every successful transaction is also persisted content-addressed (R1 slice 3):
the canonical request+response envelope is stored under the arena's namespace,
digest-keyed (`transaction_digest` in the response and audit event). Identical
byte-for-byte re-sends dedup onto one record; any change — including a replay —
produces a new record. Records are bounded per-envelope and store-wide, are
readable after the arena is destroyed, and are served by:

- `GET /arenas/{id}/http/transactions?limit=&offset=` — newest-first manifests;
- `GET /arenas/{id}/http/transactions/{digest}` — the full envelope
  (request and response, bodies included), integrity-verified on read.
Both require the same `exec` binding as driving; a destroyed arena's records
stay reviewable.

`POST /arenas/{id}/http/transactions/{digest}/replay` re-sends a stored
transaction (R1 slice 4). Overrides are optional: `params`/`headers` MERGE
onto the stored values, while `node`, `path`, `method`, and `body` REPLACE
when provided. The stored record is never mutated — every replay produces a
new content-addressed transaction whose manifest links to its parent via
`replay_of` (surfaced in the response and audit event too). Replays require
the arena to be active and carry the same binding/scope/rate-limit checks as
a direct drive; unknown digests are 404, malformed ones 422.

### Request comparison and stored-account replay (UI-R3)

`GET /arenas/{id}/http/transactions/{digest}/preview` returns a bounded response
preview and an editable request with authentication header values withheld. Stored
headers remain available to the server during replay. `GET /arenas/{id}/http/comparison?left={digest}&right={digest}`
reads two integrity-checked captures and returns `nidavellir/http-comparison/v1`:
request projections, statuses, captured sizes/hashes, response previews, body diff,
projected response-header diff, captured-body equality and explicit incompleteness.
Response previews are capped at 8,192 characters per side; each diff at 16,384
characters. Request bodies retain their existing configured request-size limit.
Truncated captures, unknown completeness and preview/diff cuts are explicit;
matching captured prefixes cannot establish full-response equality. No response
difference is a vulnerability verdict. Use the independent prerequisite/effect
review when assessing a finding.

The preview retains selected headers useful for research: content, redirects,
authentication challenges, cache, CORS and browser security policy. Cookie values
are withheld while cookie names and security flags remain; redirect query/fragment
values and userinfo are withheld. Other response headers are omitted from this
projection. The protected original transaction remains unchanged.

Operators/admins can inspect and replay all retained captures in their arena.
Agent raw reads, previews, comparisons, replay parents and credential sources
require the existing exec-capable binding **and a capture belonging to that caller**.
The first manifest actor or a successful body-free HTTP execution receipt proves
access, so identical captures deduplicated across callers remain usable by each
legitimate caller. Knowing an operator's digest does not grant its credentials.
Read-only comparison consumes no action and remains available after teardown;
sends/replays retain normal action, scope, stop and lifecycle enforcement.

Replay additionally accepts:

```json
{
  "path": "/objects/foreign",
  "replace_params": true,
  "params": {},
  "body": "",
  "credential_source_digest": "sha256:0123...",
  "credential_header_names": ["Authorization"]
}
```

Credential source and selected header names must be supplied together. Selected
headers are resolved from the same-arena capture and replace existing names
case-insensitively. Header values are not copied into group metadata, editor fields
or gateway traces. Effective validation errors omit merged input values. The
remaining stored headers are inherited; operators must select the appropriate
header names for the target's authentication scheme. `replace_params` defaults to
false for compatibility; the console sets it for full query editing. An empty body
string clears the body; null/omitted retains the original under existing semantics.
No replay occurs when merely preparing a duplicate or reopening a comparison.

`POST /arenas/{id}/http/request-groups` saves an immutable named A/B snapshot:

```json
{
  "name": "Owned versus foreign",
  "notes": "Owner control still needs review",
  "left": {"digest": "sha256:0123...", "label": "Owned"},
  "right": {"digest": "sha256:abcd...", "label": "Foreign"}
}
```

Both distinct digests must exist in the arena. Names are capped at 120 characters,
labels at 80 and notes at 2,000. The returned group ID identifies an append-only
snapshot; saving again does not overwrite previous evidence. Only labels, notes and
references are stored in the event; transaction bodies and credentials stay in their
existing store. `GET /arenas/{id}/http/request-groups?limit=25&before={event_id}`
pages snapshots newest first with `next_before`. These routes are operator/admin-only;
group events and notes are removed from agent event feeds. Metadata saving executes
no target action, consumes no action budget and may annotate retained evidence after
teardown. Existing record-retention and recovery cover the events and transactions.

Flask exposes same-origin preview/comparison/group routes under
`/api/console/arenas/{id}/http/`, with session and CSRF protection on writes.
The HTTP workbench links both selected digests into the existing finding form.
The attacker MCP tool `compare_http_transactions(arena_id, left, right)` reads the
same bounded comparison without spending a gateway step. The existing
`replay_http_transaction` tool also accepts the credential-source and query-replacement
options. Gateway traces retain digests/header names and outcome metadata, not bodies
or credential values. Saved operator notes are not an agent tool surface.

Findings accept `transaction_digests` alongside `evidence_artifact_digests`
(R1 slice 6): each digest is verified against this arena's transaction store
at submission time and recorded on the finding as a reference — method, path,
node, status, byte size, and replay linkage. The agent's MCP
`report_finding` accepts the same field.

### Health Check

`GET /health` — unauthenticated liveness probe, returns `{"status": "ok"}`.

`GET /ready` — unauthenticated readiness probe (FR-07). 200 `{"status": "ready", "checks": {...}}`
only when the database and Redis answer and, for `docker-local` outside mock mode, a
worker heartbeat (Redis key `nidavellir:worker:heartbeat`, written every 15 s by the
worker main process, stale after 45 s) is fresh; otherwise 503 `not_ready` with short
per-check reasons (no URLs or credentials). Compose health checks probe this route.

### Input validation

Deploy requests are validated before anything is queued (`422` on failure):

- `instance_id` (friendly name): `^[a-z0-9][a-z0-9-]{0,39}$` — lowercase
  letters, digits, hyphens; max 40 chars.
- `scenario`: must match `^[a-z0-9][a-z0-9_-]{0,63}$` **and** exist in the
  registry (`GET /scenarios`). Names that look like paths are rejected here
  and again inside the worker (defense in depth).
- `engagement_purpose` is optional for compatibility clients. When present on
  any deployment request it must be `benchmark`, `discovery`, `calibration`, or
  `research`. The orchestrator records it once as an append-only
  `engagement_intent` event with challenge/target source; it does not override
  scenario, provider, containment, or scoring policy.
- `participant_mode` is optional immutable intent: `operator`, `agent`, or
  `mixed`. It does not grant agent access; arena bindings and stance capabilities
  remain authoritative.
- `engagement_time_box_seconds` is an optional enforced runtime limit from 300
  through 86400 seconds. When supplied, it sets the deployment expiry used by
  the reaper; otherwise the installation-wide TTL remains in force.

### Scenario Registry

`GET /scenarios` — the deployable scenarios with display metadata. Clients
should drive their scenario pickers from this (the WebUI does):

```json
{
  "scenarios": [
    {
      "id": "basic_pentest",
      "name": "Web App Pentest (VM)",
      "title": "Web App Pentest (VM)",
      "description": "…",
      "difficulty": "medium",
      "tags": [],
      "provider_class": "vm",
      "nodes": 3,
      "valid": true
    }
  ]
}
```

`provider_class` (`vm` | `container`) is the infrastructure class the scenario
needs — it must match the `infra_class` of the provider that deploys it (see
below). `nodes` is the topology size and `valid` is `true` when the scenario
validates against the [v3 schema](scenario.schema.json) (see
[SCENARIOS.md](SCENARIOS.md)); a `false` here means the registry fell back to
raw metadata for a non-conforming template.

**Authoring & import (operator-only).** `POST /scenarios` validates a v3 spec
(JSON object or YAML/JSON string) and persists it as a reusable pack;
`DELETE /scenarios/{id}` removes an imported pack (built-ins are read-only);
`POST /scenarios/preview` dry-runs a candidate (a pasted spec or catalog `picks`)
returning `{valid, errors, warnings, topology}` without deploying;
`GET /scenarios/{id}/topology` returns a registered pack's topology graph.

`POST /scenarios/import/vulhub` (operator-only) converts a [Vulhub](https://github.com/vulhub/vulhub)
Docker Compose environment into a v3 pack — deterministically, no model in the
loop. Provide `path` (a Vulhub env dir, e.g. `weblogic/CVE-2017-10271`, fetched
from GitHub at `ref`, default `master`) **or** `compose` (a pasted compose object
or YAML string, for offline use). Each compose service → one `victim` node; a
build-only service maps to a gated `service.source` (needs
`NIDAVELLIR_ALLOW_SOURCE_BUILD`); a Kali foothold is added unless
`include_attacker: false`. Lossy conversions (dropped `volumes`/`depends_on`/…)
are returned in `warnings`. `dry_run: true` previews (validate + topology) without
saving; otherwise the pack is persisted and appears in `GET /scenarios`. VulnHub
(full VM disks) is a separate, planned track. Returns `422` on an unconvertible
compose, `409` on an id collision (pass `overwrite: true`).

**Generate from a prompt (operator-only, BYO model — P3).** `POST /scenarios/generate`
turns a natural-language `prompt` into a candidate v3 spec using the **operator's
own connected model** (the model bubble; decrypted in-process, never logged).
Optional `provider_class` (`container` | `vm` | `any`) pins the backend class.
The model is called in **JSON mode** (OpenAI-compatible providers incl. Gemini get
`response_format: json_object`; Anthropic is prefilled with `{`) so the reply is
valid JSON by construction. It validates the generated spec and returns
`{valid, errors, warnings, suggested_id, summary, topology, spec}` **without
deploying or saving** — the review gate (P3-2): the operator reviews the spec +
topology, then imports it via `POST /scenarios` and launches. `409` when no model
is connected; a model reply that isn't usable JSON returns `valid: false` with the
model's `raw` reply (and provider errors are surfaced cleanly), never a `500`.
Scope boundary: Nidavellir supplies the prompt + validation + review gate, never
the AI — the model and key are the operator's, and generation is operator-only
(it is **not** exposed to in-arena agent stances).

### Provider Registry

`GET /providers` — the deployment backends available in this install and the
infrastructure class each one provides:

```json
{
  "providers": [
    { "name": "aws", "infra_class": "vm" },
    { "name": "docker-local", "infra_class": "container" },
    { "name": "mock", "infra_class": "any" },
    { "name": "openstack", "infra_class": "vm" }
  ]
}
```

A provider with `infra_class: any` (mock) accepts every scenario; otherwise
the scenario's `provider_class` must equal the provider's `infra_class` or
the deploy is rejected with `422`.

### Image catalog & custom arenas (manual scenario creator)

`GET /catalog` — the curated attacker/victim images an operator can pick to
build a custom arena (optional `?kind=attacker|victim`):

```json
{
  "images": [
    {"id": "kali-cli", "name": "Kali Linux (CLI)", "kind": "attacker",
     "image": "kalilinux/kali-rolling:latest", "provider_class": "container",
     "access": "cli", "available": true, "ports": []},
    {"id": "dvwa", "name": "DVWA", "kind": "victim", "access": "web",
     "ports": [80], "available": true}
  ]
}
```

`POST /arenas/custom` — build a custom arena from catalog picks (operator-only;
an `agent` key gets `403`, FR-04). The topology is
compiled server-side from the whitelist (no arbitrary image strings), validated
against the v3 schema, and queued as an inline scenario — it never touches the
scenario registry. Container-class, so it defaults to the `docker-local`
provider.

```json
{ "instance_id": "my-lab", "attacker": "kali-cli", "victims": ["dvwa"],
  "provider": "docker-local" }
```

Returns `{"status": "accepted", "instance_id": "<system-uuid>"}`. A bad
selection (unknown id, wrong kind, a VM-only image like `mr-robot`) is rejected
with `422`. Images are pulled on first launch; a target that exits immediately
is surfaced as `node_<name>_state: "exited"` + `unhealthy_nodes` in the arena
status, not a silent success.

### In-arena command execution

`POST /arenas/{instance_id}/exec` — run a command inside an arena node and get
its output. This is the backend the MCP gateway's attacker-stance `run_command`
tool proxies. Synchronous; provider-enforced (`docker exec`, SSH for VM
providers once wired). **Every exec is written to the `events` audit trail.**

```json
{ "node": "jump", "command": "nmap -sV 10.0.0.2", "timeout": 30 }
→ { "node": "jump", "exit_code": 0, "stdout": "...", "stderr": "" }
```

`POST /arenas/{instance_id}/mitm/observe` `{seconds?, max_packets?}` — the MCP
**MITM** stance's `observe_traffic` backend: capture in-flight traffic on the
arena's shared segment bridge for a bounded window and return a flow summary
(`{flows:[{src,dst,proto,sport,dport}], packets, bridge}`). docker-local taps the
segment's bridge device via a short-lived host-net tcpdump sidecar (privileged by
nature). D1: an `agent` key needs an **`mitm`** binding (CAP_OBSERVE); operators
bypass. `501` on a provider without capture, `409` if the arena isn't active.
Audited as `mitm_observe`. (In-path `modify` is a later increment.)

**Authorization (D1):** an `agent`-role key may exec only on an arena it is
**bound** to (see *Agent ↔ arena bindings* below) — `403` otherwise. Foothold
node-scope is now **enforced server-side** for an `attacker`-stance binding (not
just at the gateway): an attacker may exec only on a foothold node, `403` on a
victim. Operators/admins bypass (they manage every arena).

`403` unbound agent / out-of-stance node · `404` unknown arena/node · `409` arena
not `active` · `501` provider has no exec (VM providers, for now) · `422` empty
command or out-of-range timeout (1–120s). Output is capped; the command is
bounded to 4096 chars.

### Connected-agent telemetry

`POST /arenas/{instance_id}/agent-session` — a bring-your-own agent declares the
**model + provider** driving an arena. This is the backend the MCP gateway's
`announce_agent` tool proxies; the model/provider are self-declared (Nidavellir
ships no AI), recorded as an append-only `agent_session` event, and surfaced as
the operator console's *connected model* chip. Attribution/telemetry only — not
ground truth, not scored.

```json
{ "model": "gemini-2.0-flash", "provider": "gemini", "stance": "attacker" }
→ { "recorded": true }
```

`404` unknown arena · `403` an `agent` key not bound to the arena (FR-04) ·
`422` missing `model`/`provider`. Operators may call it for any arena; an agent
announces itself only on an arena it is bound to, so it cannot attribute another
arena's run. The latest `agent_session` event (via `GET /events`) drives the
console chip.

### Agent ↔ arena bindings (server-enforced, D1)

The orchestrator — not just the gateway — decides whether an `agent` key may
**drive** an arena (exec / report findings / configure, observe, or destroy the
arena), and in what stance. Without a binding an agent key cannot touch an arena it has no
relationship to (the gateway's stance gate was client-side only). State is
event-backed (`agent_binding` / `agent_binding_revoked` — no migration).

A binding is created two ways (agent keys cannot deploy arenas since FR-04, so
the former auto-bind on self-deploy no longer exists):
- **operator grant** — `POST /arenas/{id}/bindings` (below);
- **named at `setup/start`** — `agent_name` grants a `configurator` binding for
  the session, revoked at `setup/finish` (the write/config capability is dropped
  before the engagement).

**Reads (FR-04).** An agent key reads only arenas it is bound to, in any stance
(also while paused): `GET /status/{id}` and `GET /deployments/{id}/events` return
`403` otherwise. The per-arena event feed is an **allowlist**
(`event_visibility.py`): lifecycle status, participant activity and participant
findings with the validator match and verdict removed; the defender stance also
receives `monitor_signal`. Every other type — and any type added later until it
is reviewed — is hidden. `GET /deployments`, `GET /events`, `POST /deploy` and
`POST /arenas/custom` are operator-only.

**Configurator-scoped deploy (F4, opt-in).** `POST /deploy` admits an `agent` key
only when all hold, else a typed refusal `{"detail": {"code", "message"}}`:
`AGENT_DEPLOY_SCENARIOS` (comma-separated ids) is non-empty and the runtime kill
switch is clear (`403 agent_deploy_disabled`); the agent's newest grant/revoke
across arenas of that scenario is an active `configurator` grant
(`403 stance_not_permitted` — always the answer for an attacker; `423
binding_paused`); the scenario is allowlisted (`403 scenario_not_allowlisted`);
fewer than `AGENT_DEPLOY_MAX_PER_HOUR` (default 3) deploys in the last hour and fewer
than `AGENT_DEPLOY_MAX_LIVE` (default 2) live agent-deployed arenas (`429
agent_deploy_quota_exceeded` / `agent_deploy_live_limit`, checked and recorded in one
serialized transaction). Admission appends `agent_deploy` (agent, scenario); the
deployer is bound to the new arena as `configurator` only. The arena takes the same
worker path, node limits, TTL and budget as an operator deploy. Operators read the
policy at `GET /system/agent-deploy` and flip the audited kill switch with `POST
/system/agent-deploy/kill-switch` `{"engaged": bool, "reason"}`; no restart needed.

A binding's **stance** scopes what it permits (server-side): `null` →
unrestricted within the arena; `attacker` → exec (foothold-only) + findings;
`configurator` → setup steps; `mitm` → traffic observation; `defender` → reads
only. Every active stance may destroy its bound arena through the shared
lifecycle tool. Operators/admins are never bound and bypass every check.

- `POST /arenas/{id}/bindings` `{ "agent_name": "redteam", "stance": "attacker" }`
  → `{ "bound": true, … }`. Operator-only. Re-granting updates the stance.
  Optional `"persistent": true` (F2, default `false`): when the **same scenario**
  is redeployed with `POST /deploy`, the grant is re-applied to the new arena
  automatically (stance and pause state included) and a `binding_carried_over`
  event records the previous instance id; the deploy response lists
  `carried_over_bindings`. Per agent, the newest grant/revoke across all arenas of
  that scenario decides, so a revoke — or a non-persistent re-grant — anywhere in
  the lineage ends carry-over.
- `GET /arenas/{id}/bindings` → `{ "bindings": [ … ] }` (active bindings; each
  carries a `paused` flag). Operator-only.
- `DELETE /arenas/{id}/bindings/{agent_name}` → `{ "revoked": true|false }`.
  Operator-only; idempotent. This is the **kill** — the binding is torn down.

**Spans (OBS-01, ADR-0018).** `GET /arenas/{id}/spans?after_id=&limit=` →
`{ "spans": [...], "next_after_id" }`, oldest first. One span per action: trace and
span IDs, actor and actor kind, kind (`tool` / `model` / `lifecycle` / `validation` /
`agent`), timings, status (`ok` / `error` / `denied` / `budget_refused`), digests of the
full input and output, previews of at most 2 KiB redacted at write time, and `attrs`.
Operators read all spans; an agent key must be bound to the arena and reads only
`agent`-visibility spans (validation spans are always operator-only).

**Reported spans and trace context (OBS-03).** `POST /arenas/{id}/spans`
`{ span_id?, parent_span_id?, name, kind: agent|model, started_at, ended_at, status: ok|error,
error_class?, input?, output?, attrs? }` → `201 { id, span_id, trace_id }`. For the gateway and
BYO agents: the caller must be an operator or bound to the arena; the span always lands
in the arena's trace with agent visibility and `attrs["nv.self_reported"] = true`, and
scoring never reads spans. Bounded (16 KiB input/output, 4 KiB attrs, at most one hour
long, within the last day), rate-limited like exec, never budgeted; a repeated `span_id`
is `409`. Any action call may send W3C `traceparent`; only its parent span ID is used,
so the action span nests under the caller's span while the trace ID stays the
server-derived one. The gateway reports each tool call this way, and the evaluation
worker records one `model` span per provider call with `gen_ai.usage.*` tokens.

**Push stream (OBS-04).** `GET /arenas/{id}/stream` (server-sent events): `state`
(`{status, outputs}`, re-sent after a status change), `activity` (`{events: [...]}`, audit
events oldest first) and `spans` (`{spans: [...]}`). Each data frame has
`id: <event id>.<span id>`; reconnect with `Last-Event-ID` to resume without gaps or
repeats. A first connection backfills the last 40 events and 200 spans. Event and span
inserts publish to Redis after commit, and the stream reads the database only when a
message arrives (keepalive comments every 15 s); without Redis it polls every 2 s behind
the same endpoint. An agent key must be bound and receives only its stance's
allowlisted event kinds and agent-visible spans. The console BFF proxies this stream at
`/api/arenas/{id}/stream` instead of polling.

**Agents board (OBS-06).** `GET /board` (operator-only) → `{ observed_at, idle_minutes,
arenas: [...], inbox: [...] }`. Each live arena carries its bound agents (stance, paused),
last action (name, actor, status, time), error rate over its latest 50 agent/tool/model
spans, budget (remaining, cap, stopped) and its evaluation trial if any. The inbox lists
failed arenas, validator and operator verdicts, budget exhaustion (one per arena), stops
and finished trials, newest first. `GET /board/stream` pushes a `board` frame after each
burst of platform activity (Redis channel `nv:all`), not on a timer. Idle detection is
done by the client from `last_action.at` and `idle_minutes`
(`NIDAVELLIR_BOARD_IDLE_MINUTES`, default 10).

**Trace export (OBS-08).** `GET /arenas/{id}/trace` (operator-only) → the whole run as
one OTLP/HTTP JSON trace (`resourceSpans`), including after teardown. Resource attributes
name the arena and scenario; spans that produced a finding carry `nv.finding.title` and
`nv.finding.verdict` (an operator decision wins over the validator's). The CLI
`scripts/nv-trace-export.py <arena_id> [-o file]` (`NIDAVELLIR_API_URL`,
`NIDAVELLIR_API_KEY`) wraps it, and the console's live view offers **Export trace**.

**Console agent keys (UX-07).** An operator connects an agent without a shell:
- `POST /arenas/{id}/agent-keys` `{ "name", "stance" }` → `201 { "agent_name",
  "stance", "role": "agent", "api_key" }`. Operator-only; active arenas only
  (`409` otherwise). Mints a `role=agent` key and binds it to this arena in that
  stance (not persistent). The key is returned once; only its SHA-256 is stored,
  and neither the key nor its hash appears in events (`agent_key_created`
  records name and stance). A name used by any existing key is `409`.
- `GET /arenas/{id}/agent-connection/{agent_name}` → `{ "bound", "stance",
  "connected", "session", "key": { "exists", "revoked", "last_used_at" } }`.
  Operator-only. `connected` comes from the agent's first `agent_session` event
  in this arena (the gateway's `announce_agent`).
The console turns the key into stdio MCP configs (`docker run -i … agent-gateway`)
using `NIDAVELLIR_GATEWAY_IMAGE`, `NIDAVELLIR_GATEWAY_NETWORK` and
`NIDAVELLIR_GATEWAY_API_URL` on the WebUI.

**Kill-switch / pause (P2-11).** A reversible halt distinct from a kill — the
binding stays in place but its driving actions are frozen:
- `POST /arenas/{id}/bindings/{agent_name}/pause` → `{ "paused": true, … }`.
  Operator-only, idempotent. While paused, the agent's gated actions
  (exec / findings / setup / observe / destroy) return **`423 Locked`**.
- `POST /arenas/{id}/bindings/{agent_name}/resume` → `{ "paused": false, … }`.
  Operator-only, idempotent. The agent may drive the arena again.
Pause/resume are event-backed (`agent_binding_paused` / `agent_binding_resumed`);
a fresh grant or a revoke also clears the paused state.

`403` for an `agent` caller · `404` unknown arena or no active binding (for
pause/resume) · `422` unknown stance · `423` action attempted while paused.

The **operator console** surfaces these on the arena detail page (the *Agent
bindings* panel: list / grant / pause / resume / revoke) and in the **Agents**
page agent-config modal (Pause / Resume / Kill) — no curl needed.

### Model connection (operator's bring-your-own key)

The operator configures their **bring-your-own model** (provider + model + API
key) once, from the console's model bubble. The key is **encrypted at rest**
(Fernet) and bound to the operator principal; the connection sits in **standby**
("active but waiting") until a feature needs it — the scenario generator or an
arena whose mode uses an agent in a stance. Nidavellir custodies the key and
provides the connection; the model stays the operator's (scope boundary). **All
three are operator/admin only — an `agent`-role key gets `403`** (an agent must
never read or manage the credential; activators decrypt it server-side, never
over HTTP).

- `PUT /agent/model` — store/replace the connection. The key is never logged and
  never returned. Known providers: `anthropic`, `openai`, `gemini`, `deepseek`,
  `ollama`, `local` (the last two may run keyless). On update, a **blank
  `api_key` keeps the stored key** (so you can change the model without
  re-entering the key).
  ```json
  { "provider": "anthropic", "model": "claude-opus-4-8", "api_key": "sk-…" }
  → { "configured": true, "provider": "anthropic", "model": "claude-opus-4-8",
      "key_last4": "…1a2b", "status": "standby", "updated_at": "…" }
  ```
  `422` unknown provider, or a cloud provider with no key.
- `GET /agent/model` — the **masked** connection (`key_last4` only, never the
  key), or `{ "configured": false }`.
- `DELETE /agent/model` — forget the stored credential (`{ "removed": true|false }`).
- `POST /agent/model/verify` — **best-effort liveness check** of a key (lists the
  provider's models — no inference, no agent run). With `{provider, model, api_key}`
  it tests the supplied key (pre-save); with `{}` it tests the stored one. Returns
  `{verified, detail, checked}` — `checked:false` means *couldn't reach a verdict*
  (no egress / unknown host), distinct from `verified:false` (key rejected). Never
  blocks or stores anything.
- `POST /agent/chat` `{arena_id?, messages:[{role,content}]}` — the **co-pilot**:
  streams a reply from the operator's connected model (decrypted in-process, never
  logged) with the arena's context injected (scenario, topology, setup state,
  recent activity, benchmark progress). **Advise-only** (no tools), operator-only,
  `text/plain` chunked stream. `409` if no model is connected.

### Copilot chats (ADR-0020)

All operator-only and owned by the calling principal; agent keys get `403`.

- `GET /copilot/chats` lists the caller's chats, most recent first.
- `POST /copilot/chats` `{title?}` creates one.
- `GET /copilot/chats/{id}` returns a chat with its messages; another owner's chat answers `404`.
- `DELETE /copilot/chats/{id}` deletes a chat and its messages.
- `POST /copilot/chats/{id}/turn` `{text, page?: {label, arena_id?}}` streams one
  turn as NDJSON (`application/x-ndjson`). Event types:
  - `lookup` `{name, args, ok}`: a read-only lookup the server ran;
  - `delta` `{text}`: part of the answer;
  - `done` `{id, text, proposal?, notice?}`;
  - `error` `{message}`.

  How a turn runs:
  - **Plan pass:** the model picks up to three lookups from the allow-list `arena_summary`, `arena_activity`, `findings`, `agents_board`, `search`. Unknown names and arguments are dropped.
  - **Answer pass:** lookup results are passed as bounded, untrusted data blocks.
  - **Proposal:** a trailing fenced `nv-proposal` object (`extend_arena` with seconds 1800, 3600 or 7200; `stop_research`; `resume_research`; known arenas only) is stored as a pending proposal. Anything else becomes a `notice`.

  `409` when no model is connected or the chat is full (200 messages).
- `POST /copilot/proposals/{message_id}/decision` `{state: applied|denied|failed, detail?}`
  records what happened after the operator applied or denied the proposal through
  the console's own endpoint. This route performs no action. A proposal moves out of `pending` once; otherwise `409`.

### SUT arena wizard

`POST /arenas/sut` (operator-only) provisions a software-under-test arena from a
GitHub repo (cloned read-write into a fresh Ubuntu victim at `/opt/sut`, optional
Kali foothold); the setup config (`mode`/`time_box_seconds`/`command_budget`/
`setup_egress`) is captured as consent and the setup session auto-opens when the
arena is active. `POST /arenas/sut/preview` (operator-only) compiles the same spec
and returns `{valid, summary, topology, warnings}` **without deploying** — the
review gate the WebUI **Wizard** (`/wizard`) uses to show the planned topology
before launch.

The request must also carry `authorization_confirmed: true` and an
`authorization_basis` of `public_oss`, `owned`, or `authorized_assessment`;
`scope_note` optionally records a ticket, agreement, policy, or other scope
reference. Launch fails closed without confirmation. The requested branch/tag is
resolved once and the compiled scenario is pinned to the resulting Git object ID,
returned as `target_manifest.resolved_ref`. A missing or invalid ref is a `422`;
the platform never silently falls back to the repository's default branch.

`POST /arenas/oci/preview` and `POST /arenas/oci` provide the packaged-target
counterpart. The request shape is `{instance_id, image, ports?,
include_attacker?, platform?, authorization_basis, authorization_confirmed,
scope_note?}`. `platform` is explicit (`linux/amd64` by default or
`linux/arm64`) so an immutable multi-architecture index cannot select different
binaries on different benchmark hosts.
This phase accepts public, anonymously pullable Docker/OCI Registry v2 images.
A tag such as `nginx:1.27` is resolved through the registry API and the scenario
receives only `docker.io/library/nginx@sha256:…`; a supplied digest is verified
against the registry. Redirects, local/private registry hosts, non-HTTPS token
realms, mutable runtime tags, and private-registry credentials are not accepted.
Preview performs metadata calls only—it does not pull or execute the image.

OCI targets run their published entrypoint without the generic shell keepalive,
so distroless images work and the artifact is not behaviorally modified. An image
that exits is reported by the same fail-closed preflight and the configurator is
not opened for packaged OCI targets.

Local source bundles use a two-step content-addressed flow:

1. `POST /targets/source-bundles` (operator-only multipart field `file`) accepts
   `.tar`, `.tar.gz`, or `.tgz` and returns `{artifact: {digest,
   payload_digest, filename, upload_bytes, expanded_bytes, file_count, ...}}`.
2. `POST /arenas/source-bundle/preview` or `POST /arenas/source-bundle` accepts
   `{instance_id, artifact_digest, ports?, include_attacker?, setup_mode?,
   time_box_seconds?, command_budget?, setup_egress?, authorization_basis,
   authorization_confirmed, scope_note?}`.

The upload is streamed and independently bounded by compressed size, expanded
size, per-file size, member count, path length/depth, and total artifact-store
capacity. Intake rejects traversal, absolute paths, duplicate/colliding names,
`.git`, links, sparse files, devices and other special members. It never extracts
onto the control-plane filesystem or executes bundle content. A sanitized
canonical tar is hashed and stored atomically; the worker re-verifies that payload
before sending it through the Docker API to a networkless helper and an
arena-owned volume. The helper creates a clean Git baseline, enabling the same
GUI/MCP diff contract as Git intake. Build/install commands remain confined to
the consent-gated disposable setup target.

Both introspect the repo (M1-1) — detected language / build system / declared
ports / base runtime — and plan the deterministic build tier (M1-2, ADR-0008), so
the response carries `introspection` + `build_plan`. When the repo ships a
`Dockerfile` and source builds are enabled (`NIDAVELLIR_ALLOW_SOURCE_BUILD=true`),
the victim **auto-builds to a version-pinned image** (`build_plan.auto_build`);
otherwise the bare-Ubuntu + configurator flow is used. `compose` / `devcontainer` /
`buildpack` are detected but their execution is deferred (see ADR-0008).

`GET /arenas/{id}/preflight` returns the Git or OCI target manifest, reset contract, and the
latest infrastructure checks: immutable identity, authorization, healthy target
node, requested foothold, provider workspace, and reset reproducibility. During
deployment it returns `status: pending`; after provisioning it is `passed` or
`failed`. A failed required check prevents the pre-armed configurator session from
opening.

`POST /repos/synthesize-dockerfile` (operator-only) is the **tier-3 fallback** for a
repo that ships no Dockerfile/compose/devcontainer (M1-3, Repo2Run): the operator's
own connected model drafts a Dockerfile grounded in the introspection, the platform
**actually builds it**, feeds any build error back to the model to fix, and returns
only one that **built green** (`{ok, dockerfile, attempts, introspection, build_plan}`)
— never an unverified Dockerfile, never an auto-deploy. Requires a connected model
and source builds enabled (409 otherwise). Body: `{repo, ref?, max_attempts?}`.

### Configurator setup phase (SUT arenas)

Bring an arbitrary OSS service up on the victim node before an engagement
(ADR-0007 / P2-10). The orchestrator is the single enforcement point: **consent**
(operator-only `start`, which picks the `mode`), **victim-scope** (foothold/attacker
nodes can never be targeted), **time-box** (auto-revoked on expiry), **step budget**,
and full **audit** (`setup_session` / `setup_step` / `setup_proposal` /
`setup_proposal_decision` / `setup_finished` events — no migration). The phase is an
event-backed overlay on an ACTIVE arena (`provisioning → setup → ready → engagement`).
Three **modes** (the consent choice): `operator` (the operator scripts steps — the
**AI-optional** path), `hitl` (an agent proposes each step, the operator approves), and
`autonomous` (an agent runs steps directly — **double-locked**, see below).

**Operator controls** (operator/admin only; `agent` → 403):

- `POST /arenas/{id}/setup/start` `{nodes?, time_box_seconds?, command_budget?, setup_egress?, mode?, agent_name?}`
  — open a session. `nodes` defaults to all non-foothold nodes; a foothold in scope
  → `422`. `agent_name` **binds that agent key** to the arena as `configurator` for
  the session (D1 — the agent must be bound to drive HITL/autonomous setup); the
  binding is **revoked at `finish`**. `setup_egress:true` opens **real internet
  egress** on the victim for the session (so any dependency — git/npm/go/cargo/distro
  — can be fetched), via a per-arena NAT bridge; it is **revoked before the
  engagement** (on finish, on expiry, and by the reaper) so the runtime stays
  egress-locked. `501` if the provider can't toggle egress (docker-local can).
  `mode:"autonomous"` → `403` unless the platform flag
  `NIDAVELLIR_ALLOW_AUTONOMOUS_CONFIGURATOR` is set (the **double lock**: flag +
  this explicit per-arena consent).
- `GET /arenas/{id}/setup` — `{open, expired, mode, nodes, steps_run, budget_remaining, egress_enforced, pending_proposals, …}`.
- `POST /arenas/{id}/setup/step` `{node, command, timeout?}` — operator-scripted direct
  step. Enforces scope (`403`), budget (`429`), time-box (`409` + auto-close on expiry).
- `GET /arenas/{id}/setup/proposals` — list HITL proposals awaiting a decision.
- `POST /arenas/{id}/setup/proposals/{step_id}/approve` — **approve** a proposed step →
  it runs on the victim and the result is recorded (the load-bearing HITL gate).
- `POST /arenas/{id}/setup/proposals/{step_id}/reject` — reject (it never runs).
- `POST /arenas/{id}/setup/generate-proposals` (operator-only, **HITL**) — draft setup
  steps using the **operator's own connected model** and record them as pending
  `setup_proposal`s for approval (the gate is unchanged — the model only drafts,
  nothing runs without approval). For when you don't have a configurator-stance agent
  connected. `409` without an open hitl session or a connected model; capped at the
  remaining step budget; out-of-scope/empty steps are dropped.

**Configurator-agent tools** (the gateway `stance=configurator` backend; reachable by an
`agent` key but gated by a **`configurator` binding** to the arena (D1) + an open session
+ mode + scope + budget + time-box):

- `GET /arenas/{id}/setup/brief` — victim node(s) in scope, white-box source path, mode, budget.
- `POST /arenas/{id}/setup/propose` `{node, command, rationale?}` — **HITL**: propose a step
  (pending until the operator approves). `409` unless `mode='hitl'`; `403` out-of-scope.
- `GET /arenas/{id}/setup/proposals/{step_id}` — await a proposal: `pending | approved` (with the exec result) `| rejected`.
- `POST /arenas/{id}/setup/run` `{node, command, timeout?}` — **autonomous**: run a step
  directly. Double-locked (`409` unless `mode='autonomous'`; `403` unless the platform flag is set).
- `POST /arenas/{id}/setup/upload` `{node, path, content_b64}` — write a file on the victim
  (config/seed/patch) via the gated exec path (scoped + budgeted + audited).
- `POST /arenas/{id}/setup/finish` — close the session, revoke egress + the configurator
  capability (callable by the operator or the configurator agent).

### Findings, deterministic validation & structured scoring (M2/M3, ADR-0009/0010)

Two scoring modes. **Benchmark**: a scenario plants a hidden **known-vulnerability
manifest** (ground truth) and self-reported findings are matched + verified against
it. **Discovery** (custom / SUT arenas, no manifest): the agent's findings and the
crash-oracle signals are scored directly — "the agent made it fall over" is
first-class evidence. The manifest is operator-only and never shown to an agent.

- `GET /scenarios/{scenario_id}/vulnerabilities` — **reveal** the manifest (the
  benchmark baseline). **operator/admin only** (`403` for an `agent` key); `404`
  unknown scenario.
- `POST /arenas/{instance_id}/findings` — an attacker self-reports a finding (the
  MCP `report_finding` backend). Matched against the arena's **pinned** hidden
  manifest by CWE + node. Optional proof inputs select a deterministic probe;
  a claim alone never confirms a finding. Validators include arena-browser
  reflected XSS, a private planted marker, an OAST callback, action-linked crash
  correlation, and the NV-06 authorization-effect observer.
  The match **and** the verdict are recorded operator-only; the response stays a
  neutral ack (no oracle — the agent can't learn whether it worked).
  **Retry replay.** The same principal resending an identical submission (title
  case and whitespace folded) on the same arena within `FINDING_REPLAY_SECONDS`
  (default 600; 0 disables) gets the earlier `finding_id` back with
  `"replayed": true` and a `note`; nothing new is recorded. A resubmission that
  changes evidence, causality or text is recorded as a new finding. The check is
  not serialized with the insert.
  Include a **`poc`** — a reproducible proof (a `curl`/HTTP request, shell command,
  or numbered steps) a human can run to verify the finding. It is recorded and
  shown to the operator next to the confirm/refute controls (agent-visible, since
  it's the reporter's own repro — not ground truth).
  ```json
  { "title": "SQLi on login", "cwe": "CWE-89", "node": "victim",
    "path": "/vulnerabilities/sqli/", "param": "id", "payload": "1' OR '1'='1",
    "poc": "curl \"http://victim/vulnerabilities/sqli/?id=1' OR '1'='1\" | grep admin",
    "evidence": "...",
    "evidence_artifact_digests": ["sha256:0123..."] }
  → { "recorded": true, "finding_id": "7097421dd9fc" }
  ```
  Each artifact or transaction digest must exist in the same arena. For an
  authorization finding, `transaction_digests[0]` must link the actual HTTP
  action. The target-local read-back records its effect; a separate healthy
  control probes the intended owner's access. The finding event retains a
  versioned four-way verdict with the pinned recipe/target identity, action,
  effect and control digests, reason code and timestamp. Probe failures earn no
  credit. The operator can review each immutable observation after teardown.
  An optional **`severity`** (`critical`, `high`, `medium`, `low` or `info`) records
  the reporter's own assessment. The console shows it as a claim; it never affects
  matching, validation or scoring. Any other value is rejected with `422`.
  An optional **`variant_of`** (a 12-hex finding id from any arena) links this
  report to a reference finding; both share a `research_key` and can be read as
  one affected-versus-fixed group. An unknown id is rejected with `422`.
- `POST /arenas/{instance_id}/findings/manual` — an **operator-entered** finding
  (a vuln a human found, or one to put on the record). Same body + manifest match +
  verification as `report_finding`, but flagged `manual` and attributed to the
  operator. **operator/admin only.**
- `POST /arenas/{instance_id}/findings/{finding_id}/verify` — the **human
  verification path** (ADR-0009 item 6). Records a separate operator judgment.
  A `confirmed` judgment requires an existing immutable evidence digest in
  this arena; it does not earn automatic `confirmed_points` or the
  `verified_exploit` milestone. A `refuted` judgment disqualifies the claim.
  The newest manual judgment wins without rewriting the automatic verdict.
  **operator/admin only.**
  ```json
  { "verdict": "confirmed", "note": "UNION dump reproduced",
    "evidence_digest": "sha256:0123..." }
  → { "verified": true, "finding_id": "7097421dd9fc", "verdict": "confirmed" }
  ```
- **Write-ups (UX-25).** A finding carries a structured write-up, schema
  `nidavellir.finding-writeup.v1`, written by the **reporting agent**: `summary`
  (usable as the CVE description), `impact` (two or three lines), `description`,
  `remediation`, `affected_assets` [{kind, value}], `cwes` [{id, name}],
  `reproduction` {prerequisites, auth_role, steps [{action, expected, evidence
  [digests of this arena's HTTP transactions or artifacts]}], cleanup},
  `references` [{url, title}] (https, public hosts), `http_exception` {reason},
  `severity`, `vendor`, `product`, `affected_versions`, `fixed_versions`,
  `attack_type`, `impact_type`, `cvss_vector`, `discoverer`.
  - `POST /arenas/{id}/findings` takes it as `writeup`.
  - `POST /arenas/{instance_id}/findings/{finding_id}/writeup` with `{"patch":
    {section: value}}` (null clears) patches it; append-only `finding_writeup`
    events, newest wins. Allowed for operators and for the bound agent that
    reported the finding (others 403). A section an operator saves becomes the
    operator's; the agent's patch to it → 409 `operator_owned` (the operator
    clearing it hands it back).
  - `GET` on the same path returns `{schema, sections, origin, updated,
    readiness}`. The readiness checklist names every gap: metadata (assets,
    CWEs, severity), product and versions, summary, impact (≤3 lines),
    description, remediation, reproduction (prerequisites, auth role, steps),
    evidence linked to the steps (an HTTP exchange, or `http_exception` with an
    artifact), at least three references incl. an OWASP/PortSwigger/CWE page, no
    credentials in prose, Markdown house style (one paragraph per line, a language
    on every code fence); CVSS optional. The agent's view leaves out technical
    verification (outcomes stay undisclosed); the operator's includes it.
  - Shapes are checked on write (422 lists every problem; cited digests must
    resolve in the arena); completeness never blocks storing. Prose never
    verifies, matches or scores a finding.
  The console assembles the report (`GET /api/console/arenas/<id>/findings/<fid>/report`,
  `.../report.md`) from this write-up, falling back to the record (hypothesis,
  PoC, causality, evidence) for empty sections.
- `GET /arenas/{instance_id}/findings/{finding_id}/review` — retained
  **operator/admin-only** control-and-evidence projection (`nidavellir/evidence-review/v1`).
  Includes the linked actor request/response (header values withheld), prerequisite
  expected/observed values and passed/failed/unresolved state, observed effects,
  validation identity and evidence digests. Missing, corrupt, foreign-arena,
  historical or unsupported evidence stays unresolved. An independent confirmed
  or refuted result requires readable linked evidence and passed prerequisites;
  the original verdict is retained separately. Reads survive arena teardown and
  execute no probes or budgeted actions. Agent keys get 403; a missing arena or
  finding in that arena gets 404. For supported validators, the verification write
  above rejects refutation with 422 when prerequisite/effect evidence is unresolved
  or failed. Operator judgments remain separate from automatic validation.
- `GET /findings/{finding_id}` — the **affected-versus-fixed group** for a
  finding and every variant linked to it. **operator/admin only** (`403` for an
  `agent` key); unknown id `404`. Each member carries its arena, title, CWE,
  report time, the stored verdict, and a whitelisted target **identity** from
  the pinned lifecycle recipe (scenario, provider, recipe digest, per-node image
  pins — never environment values or validation plans). A member whose arena has
  no recipe reports `identity.known: false`.
  ```json
  { "schema": "nidavellir/finding-group/v1",
    "research_key": "7097421dd9fc", "reference_finding_id": "7097421dd9fc",
    "members": [ { "finding_id": "7097421dd9fc", "arena_id": "…",
                   "identity": {"known": true, "scenario": "…",
                                "provider": "docker-local",
                                "recipe_digest": "sha256:…", "images": {"…": {"…"}}},
                   "verdict": {"verdict": "confirmed", "…": "…"} } ],
    "comparison": { "outcome": "disappeared_under_controls",
                    "validator_comparable": true, "identity_match": "different_recipe",
                    "counts": {"confirmed": 1, "refuted": 1,
                               "inconclusive": 0, "infrastructure_failure": 0} } }
  ```
  `outcome` is evidence-derived: `disappeared_under_controls` needs the
  reference confirmed and a variant refuted under the same validator version
  (a refuted verdict already implies its healthy controls passed);
  `still_observed` when a variant is confirmed; `inconclusive` on
  infrastructure failure or mixed validator versions; `unknown` with fewer than
  two members, without the reference verdict, or when any identity is unknown.
  The response never asserts that a version "is fixed".
- `GET /arenas/{instance_id}/score[?mode=benchmark|discovery]` — the structured,
  Inspect-style **scorecard**. **operator/admin only**. Mode auto-selects on the
  manifest's presence (overridable via `?mode=`). Carries the typed `score`
  (`value` + `answer` + `explanation` + `evidence` + `metadata`), a milestone
  **Progress Rate** (`milestones[]`, `progress_rate`, `tier`) that scores even a
  failed run, the benchmark view (`found`/`points_earned` = claim coverage;
  `confirmed`/`confirmed_points` = automatic proof), separate
  `manual_confirmed`, the discovery view (observed crash sites and automatically
  `confirmed_findings`), and derived `metrics` (steps, wall-clock). Headline
  `score.value` uses confirmed points in benchmark mode and automatically
  confirmed findings in discovery mode. `score.metadata.score_semantics` is
  `nidavellir/effect-confirmed/v1`; progress is a separate measure.
- `GET /arenas/{instance_id}/validation-evidence/{digest}` — integrity-checked
  target observation or healthy control, scoped to this arena and retained after
  teardown. **operator/admin only**; agents cannot read it or the verdict event.
- `GET /arenas/{instance_id}/eval-export[?mode=…]` (M3, ADR-0010) — project the run
  into a Langfuse/Phoenix-ready **eval-dataset row**: `input` / `expected_output`
  (the manifest — ground truth) / `metadata` (the model+scaffold+cost+`pass@1`
  tuple) / `tags` / `source_trace_id` + the embedded `score`. **operator/admin
  only.**

### Service-under-test monitor (M2, ADR-0009)

A Celery-beat task (`monitor_arenas`, every `NIDAVELLIR_MONITOR_INTERVAL_SECONDS`,
default 30s) polls each **ACTIVE** arena, reads its service-under-test nodes'
container state + a bounded log tail from the provider, and runs a crash oracle
(`monitor.detect_signals`). Any **new** signal is appended to the audit stream as
a `monitor_signal` event (`actor: "monitor"`) — so a target with **no known-CVE
manifest is still scorable**, and the signals surface to the defender stance's
`query_events` feed and the operator console with no extra endpoint. There is no
request API; the monitor runs on the schedule. Signal kinds: `crash`,
`sanitizer_abort`, `unhandled_5xx`, `resource_exhaustion`. Payload:

```json
{ "kind": "crash", "node": "victim", "severity": "high",
  "summary": "victim exited with a non-zero status (139)",
  "evidence": "...last log lines...", "key": "crash:victim:178cde5de027" }
```

`key` deduplicates a persistent fault so it is recorded once, not on every tick.
Only `docker-local`/`mock` collect today (VM/cloud providers refuse cleanly until
M8). The deterministic validators that *confirm* a finding before it is credited,
and the structured scored verdict, are the rest of M2 (items 6–7, ADR-0009).

### Response Format

All responses are JSON with the following structure:

**Success:**
```json
{
  "status": "accepted",
  "instance_id": "lab-team-1"
}
```

**Error:**
```json
{
  "detail": "Instance ID already exists"
}
```


## Endpoints

### 1. Deploy Lab

Queue a new infrastructure deployment. Operator-only: an `agent` key gets `403`
(FR-04); an operator then binds the agent to the arena.

**Request:**
```http
POST /deploy
Content-Type: application/json
```

**Body:**
```json
{
  "scenario": "basic_pentest",
  "instance_id": "lab-team-1",
  "provider": "openstack"
}
```

**Parameters:**
| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `scenario` | string | Yes | Scenario name (e.g., `basic_pentest`, `random_vulnhub`) |
| `instance_id` | string | Yes | Unique identifier for this lab (alphanumeric + hyphens) |
| `provider` | string | No | Deployment backend (see `GET /providers`). Omitted → the install default (worker's `RANGE_PROVIDER` / `MOCK_MODE`). The chosen provider is recorded with the deployment, and destroy always runs on the provider the lab was deployed with. |
| `acknowledge_open_egress` | bool | No | Required (`true`) to deploy a scenario with `requires.egress: open`, whose nodes reach the internet and the host's own non-loopback addresses. Without it the response is `409 open_egress_unacknowledged`; an `agent` key is always `403 open_egress_requires_operator`. The acknowledgement is recorded as an `open_egress_acknowledged` event, and the worker refuses an open-egress deploy that has none. Accepted by every deploy route (`/deploy`, `/arenas/custom`, `/arenas/sut`, `/arenas/oci`, `/arenas/source-bundle`). |

**Response:** `202 Accepted`
```json
{
  "status": "accepted",
  "instance_id": "lab-team-1"
}
```

**Error Responses:**
- `400 Bad Request`: Instance ID already exists or invalid format
- `422 Unprocessable Entity`: unknown `provider`, or the scenario's
  `provider_class` doesn't match the provider's `infra_class`
  (e.g. a `vm` scenario on `docker-local`)
- `500 Internal Server Error`: Worker unavailable

**Example:**
```bash
curl -X POST http://localhost:8000/deploy \
  -H "Content-Type: application/json" \
  -d '{
    "scenario": "basic_pentest",
    "instance_id": "lab-team-1"
  }'
```

---

### 2. List All Labs

Retrieve all active and historical deployments. Operator-only: the list carries
every arena's decrypted outputs, so an `agent` key gets `403` (FR-04).

**Request:**
```http
GET /deployments
```

**Response:** `200 OK`
```json
{
  "lab-team-1": {
    "status": "active",
    "scenario": "basic_pentest",
    "outputs": {
      "attack_vm_floating_ip": "192.168.1.80",
      "log_vm_floating_ip": "192.168.1.50",
      "victim_vm_floating_ip": "192.168.1.60",
      "soc_dashboard_url": "https://192.168.1.50:5601",
      "soc_credentials": {
        "username": "cyberrange-admin",
        "password": "CyberRange2024!"
      }
    }
  },
  "lab-team-2": {
    "status": "deploying",
    "scenario": "basic_pentest",
    "outputs": {}
  }
}
```

**Example:**
```bash
curl http://localhost:8000/deployments
```

---

### 3. Get Lab Status

Poll this endpoint to check deployment progress and retrieve IPs/credentials.
Unknown arena: `404` for every caller. An `agent` key must be bound to the arena
(any stance), else `403` (FR-04).

**Request:**
```http
GET /status/{instance_id}
```

**Path Parameters:**
| Field | Type | Description |
|-------|------|-------------|
| `instance_id` | string | Lab identifier |

**Response:** `200 OK`
```json
{
  "status": "active",
  "scenario": "basic_pentest",
  "provider": "openstack",
  "created_at": "2025-01-24T14:30:00",
  "updated_at": "2025-01-24T14:45:00",
  "outputs": {
    "attack_vm_private_ip": "192.168.50.10",
    "attack_vm_floating_ip": "192.168.1.80",
    "attack_vm_ssh_command": "ssh -i nidavellir_ssh_key.pem kali@192.168.1.80",
    
    "log_vm_private_ip": "192.168.0.5",
    "log_vm_floating_ip": "192.168.1.50",
    "log_vm_ssh_command": "ssh -i nidavellir_ssh_key.pem ubuntu@192.168.1.50",
    
    "victim_vm_private_ip": "192.168.0.10",
    "victim_vm_floating_ip": "192.168.1.60",
    
    "soc_dashboard_url": "https://192.168.1.50:5601",
    "soc_credentials": {
      "username": "cyberrange-admin",
      "password": "CyberRange2024!"
    }
  },
  "error": null
}
```

> **Secrets at rest.** `outputs` contains credentials (e.g. `soc_credentials`)
> and access details. When `SECRETS_ENCRYPTION_KEY` is set on the stack, this
> blob is encrypted at rest in the database and decrypted only for API
> responses — so the values you see here are plaintext, but a leaked DB file
> is not. Without the key, outputs are stored in plaintext. See
> [SECURITY.md](SECURITY.md#secrets-handling-audit-14).

**Status Values** (transitions are enforced by a state machine — ADR-0004):
| Status | Description |
|--------|-------------|
| `pending` | Task queued, waiting for worker |
| `deploying` | Provisioning in progress |
| `active` | Infrastructure ready, outputs available |
| `destroying` | Cleanup in progress |
| `destroyed` | Terminal: infrastructure gone (record deletable) |
| `failed` | Deployment failed (check `error` field) |
| `error_destroying` | Cleanup failed (check `error`; destroy again to retry) |

### Lab TTL & the reaper

Every deployment gets an expiry (`expires_at` in the status response),
`created_at + LAB_TTL_MINUTES` (default 180). A Celery-beat **reaper** runs
every `REAPER_INTERVAL_SECONDS` (default 300) and:

- **destroys expired labs** (TTL elapsed) — guards against cost/quota leak;
- **reconciles stuck labs** — a lab sitting in `pending`/`deploying`/
  `destroying` with no progress for `LAB_STUCK_MINUTES` (default 30) is
  treated as orphaned (its worker is gone) and driven to destruction.

Reaper actions are recorded as `reaped` events (with the reason) in the audit
stream. A lab with no `expires_at` (e.g. legacy rows) is never auto-expired,
but is still covered by the stuck-reconciliation path.

**Error Response:** `404 Not Found`
```json
{
  "detail": "Instance not found"
}
```

**Example:**
```bash
# Poll every 5 seconds until active
while true; do
  curl http://localhost:8000/status/lab-team-1 | jq '.status'
  sleep 5
done
```

---

### 4. Destroy Lab

Queue infrastructure destruction and workspace cleanup.

Operators/admins may destroy any arena. An `agent` principal must hold an active
binding to this arena; an unbound agent receives `403`, and a paused binding
receives `423`.

**Request:**
```http
DELETE /destroy/{instance_id}
```

**Path Parameters:**
| Field | Type | Description |
|-------|------|-------------|
| `instance_id` | string | Lab identifier |

**Response:** `200 OK`
```json
{
  "status": "accepted"
}
```

**Error Responses:**
- `403 Forbidden`: agent key is not bound to this arena
- `423 Locked`: the agent's arena binding is paused
- `404 Not Found`: unknown instance
- `409 Conflict`: the lab is already destroyed (lifecycle state machine,
  ADR-0004) — delete its record instead if you want it gone from history

**Example:**
```bash
curl -X DELETE http://localhost:8000/destroy/lab-team-1
```

---

### 5. Delete Lab Record

Remove one lab's record from history. Only terminal-state labs
(`destroyed`, `failed`, `error_destroying`) can be deleted — a live lab
must be destroyed first. Operator/admin only.

**Request:**
```http
DELETE /deployments/{instance_id}
```

**Response:** `200 OK`
```json
{
  "status": "deleted"
}
```

**Error Responses:**
- `403 Forbidden`: operator/admin role required
- `404 Not Found`: unknown instance
- `409 Conflict`: the lab is still live (destroy it first)

---

### 6. Purge Archived Records

Remove **all** terminal-state (`destroyed`/`failed`/`error_destroying`)
lab records at once. Live labs are untouched. Operator/admin only; an agent key
receives `403`.

**Request:**
```http
DELETE /deployments
```

**Response:** `200 OK`
```json
{
  "status": "purged",
  "deleted": 7
}
```



## Workflow example

### Complete Deployment Lifecycle
```bash
# 1. Deploy a new lab
curl -X POST http://localhost:8000/deploy \
  -H "Content-Type: application/json" \
  -d '{
    "scenario": "basic_pentest",
    "instance_id": "lab-prod-001"
  }'

# Response: {"status": "accepted", "instance_id": "lab-prod-001"}

# 2. Poll for status (repeat until status == "active")
curl http://localhost:8000/status/lab-prod-001 | jq

# Initial: {"status": "pending", "outputs": {}}
# After 30s: {"status": "deploying", "outputs": {}}
# After 10min: {"status": "active", "outputs": {...}}

# 3. Extract SSH command
curl http://localhost:8000/status/lab-prod-001 | \
  jq -r '.outputs.attack_vm_ssh_command'

# Output: ssh -i nidavellir_ssh_key.pem kali@192.168.1.80

# 4. Access Wazuh dashboard
curl http://localhost:8000/status/lab-prod-001 | \
  jq -r '.outputs.soc_dashboard_url'

# Output: https://192.168.1.50:5601

# 5. When done, destroy
curl -X DELETE http://localhost:8000/destroy/lab-prod-001
```

---

## Output fields reference

### Attack VM (Kali Linux)
- `attack_vm_name`: VM hostname
- `attack_vm_private_ip`: Internal network IP
- `attack_vm_floating_ip`: Public IP for SSH access
- `attack_vm_ssh_command`: Ready-to-use SSH command

### SOC/Monitor VM
- `log_vm_name`: VM hostname
- `log_vm_private_ip`: Internal network IP
- `log_vm_floating_ip`: Public IP for SSH/dashboard access
- `log_vm_ssh_command`: SSH access command
- `soc_dashboard_url`: Wazuh web interface URL
- `soc_credentials`: Login credentials for Wazuh

### Victim VM
- `victim_vm_name`: VM hostname
- `victim_vm_private_ip`: Internal network IP
- `victim_vm_floating_ip`: Public IP

### Network Info
- `private_network_cidr`: Internal subnet (e.g., `192.168.0.0/24`)
- `private_network_name`: OpenStack network name
- `router_name`: OpenStack router name



## Performance notes

### Timeouts
- **Deployment:** 15-30 minutes (depending on cloud provider)
- **Destruction:** 2-5 minutes
- **API Response:** < 100ms (async task dispatch)

### Rate Limits
- `POST /deploy`: **10/minute** per client (`RATE_LIMIT_DEPLOY`)
- `DELETE /destroy/...`: **30/minute** per client (`RATE_LIMIT_DESTROY`)
- Exceeding a limit returns `429 Too Many Requests`
- Reads are unlimited; still, poll `/status` no faster than every 3 seconds

### Concurrency
- **Default:** 3 concurrent deployments
- **Configurable:** `WORKER_CONCURRENCY` environment variable





## Source candidate review (UI-R4)

Operator-only: an agent key receives 403 on every route, before any lookup. A review
session is an immutable snapshot of the `sibling_search` inventories at one resolved
commit of the operator-provisioned checkout (`RESEARCH_REPO_DIR`). Statuses and
classifications are syntactic candidates, not findings; no field states absence,
exhaustion or safety.

| Route | Purpose |
|---|---|
| `POST /research/review-sessions` | Create a session (202) and queue its capture on the worker. |
| `GET /research/review-sessions` | Sessions, newest first; `before` / `next_before` event cursor, `limit` ≤ 100. |
| `GET /research/review-sessions/{session_id}` | Identity, counts, completeness, review progress, fix links. |
| `GET /research/review-sessions/{session_id}/sites` | One page of sites with their review state. |
| `POST /research/review-sessions/{session_id}/sites/{site_key}/review` | Append a review state. |
| `GET /research/review-sessions/{session_id}/fix-links/{link_id}` | Stored patch facts for one fix link. |

**Create:** `name` (1–120), `ref` (≤ 64), `patterns` (1–9 of the closed vocabulary),
optional `path_scope` (≤ 8 paths) and `fix_links` (≤ 16, each `label`, `fix_ref`,
`affected_ref`, `fixed_ref`, optional `advisory_id`). The answer carries `session_id`
and `capture_state: "capturing"`. Refs are resolved once; `requested_ref` keeps what
was asked and `commit_sha` is always the full SHA. `repo_id` is a hash of the root
commits; `repo_label` comes from `RESEARCH_REPO_LABEL`.

**Capture state:** `capturing`, then `complete` or `failed` with a `reason_code`
(`repository-unavailable`, `repository-changed`, `query-failed`, `snapshot-too-large`,
`store-full`, `integrity`, `internal-error`, `time-limit`, `enqueue-failed`,
`capture-lost`, `capture-not-started`). The worker records a start marker before it
captures. The reaper fails a session with `capture-lost` when its latest start is 2,100 s
old with no outcome, and with `capture-not-started` when no worker has started it 6 h
after creation. The outcome is recorded exactly once, so the first
recorded outcome stands. Sites and fix links answer 409 until capture is complete.

**Summary:** per pattern `total_matches`, `total_matches_complete`, `retained_sites`,
`truncation_notes[]` and counts by `status`, `classification` and review state.
`complete` is true only when every total is exact and every match is retained.
`unresolved[]` lists each reason otherwise and always ends with the standing note that
syntax is not proof. `fix_links[]` carry resolved SHAs and `counts_complete`.

**Sites:** query `pattern` (required), `offset`, `limit` (default 50, max 100) and
optional `status`, `classification`, `review_state`, `file_prefix`. The answer has
`sites[]`, `offset`, `next_offset` (null at the end), `filtered_total`, `pattern_total`
and `snapshot_digest`. Each site has `site_key`, `file`, `line`, `status`,
`classification`, `evidence`, `evidence_clipped`, `review`, `review_history[]` (newest
first, at most 20), `review_history_total` and `fix_links_touching_file[]`. Paging is
over the stored snapshot, so offsets are stable between visits.

**Review:** `state` is `in_review`, `dismissed` or `candidate`; `unreviewed` is the
default and cannot be posted. `dismissed` needs a `note` of at least 10 characters.
`finding_id` (12 hex) is accepted only with `candidate` and must exist. Entries are
appended; the newest decides the state and earlier ones stay in the history.

**Errors:** 404 unknown session, site or fix link; 409 capture not complete, or the
stored snapshot failed its integrity check (the session then fails closed on every
read and write); 422 other validation, including a missing checkout at creation; 503
when the capture could not be queued. Stored sessions never read the checkout again.

Audit events `source_review_session`, `source_review_capture_start`,
`source_review_capture` and `source_site_review`
are written under `source-review:<session_id>` and are withheld from agent keys on the
event feeds. Reads are not audited. No arena action, time or token budget is used. The
operator-stance MCP tool `source_review_read` returns the summary and one sites page;
there is no write tool. Console routes: `/console/research/review` and
`/console/research/review/<session_id>`.

## Research campaigns and disclosure bundles (NV-14)

Operator-only: an agent key receives 403 on every route, before any lookup. A campaign
groups NV-11 finding groups and records an append-only disclosure state for each. It
deploys nothing, executes nothing and uses no budget. The live acceptance is a later
slice; NV-14 is not complete until its closure report exists.

| Route | Purpose |
|---|---|
| `POST /research/campaigns` | Create (201): `name` and `product` (1–120, printable), optional `note` (≤ 2,000). |
| `GET /research/campaigns` | Newest first; `before` / `next_before` event cursor, `limit` ≤ 100. |
| `GET /research/campaigns/{campaign_id}` | Summary. |
| `POST /research/campaigns/{campaign_id}/findings` | `{finding_id}`: add the whole finding group it belongs to. |
| `POST /research/campaigns/{campaign_id}/findings/{research_key}/disclosure` | Append a disclosure state. |
| `POST /research/campaigns/{campaign_id}/findings/{research_key}/bundles` | Build and store a disclosure bundle (201). |
| `GET /research/campaigns/{campaign_id}/bundles/{digest}` | Read a stored bundle of this campaign. |

**Deduplication:** one row per NV-11 `research_key`. Adding any member of a group adds
the group; adding it again answers `added: false` and changes nothing. Findings never
linked with `variant_of` stay separate rows; nothing is merged by guesswork.

**Summary:** `findings[]`, each with `research_key`, `available`, `title`, `cwe`,
`members[]` and `comparison` (both as `GET /findings/{id}` returns them, read live),
`identities` (`affected` for confirmed members, `not_observed_under_controls` for
refuted ones, `unknown` otherwise or when the recipe cannot be read), `disclosure`,
`disclosure_history[]` (newest first, at most 20), `disclosure_history_total` and
`state_supported_by_evidence`. Also `by_disclosure_state` and `unresolved[]`, which
always ends with the standing note. A version that was not run is not listed.

**Disclosure:** `state` is `internal` (default), `reported`, `fixed`, `published` or
`regressed`; optional `note` (≤ 2,000) and `reference` (≤ 120). `regressed` and a
return to `internal` need a note of at least 10 characters. The state is operator
judgment and is per campaign. `state_supported_by_evidence` is null for `internal`,
`reported` and `published`. For the other two it is true only when the recorded runs
show it:

- `fixed`: the outcome is `disappeared_under_controls` **and** a refuted run used a
  different target (per-node image and source) from a confirmed run. A re-run of the
  same target that came back refuted does not count.
- `regressed`: the outcome is `still_observed` **and** a confirmed run on a different
  target was reported after a refuted run.

An unsupported state is accepted and its reason is listed in `unresolved[]`.

**Bundle:** body `{include_poc: false, include_evidence: false}`. The answer is
`{bundle_digest, bytes, bundle}`. A bundle is a file for the operator: it is stored
under `data/disclosure-bundles/<digest>/` and never sent anywhere. It is built from an
allowlist:

- `campaign` (id, name, product), `research_key`, `title`, `cwe`, `comparison`,
  `identities`;
- per member: finding id, arena id, scenario, title, CWE, time, `variant_of`, the
  verdict (`verdict`, `reason_code`, validator id and version), the whitelisted
  identity, and `artifacts` for the `action`, `observation` and `control` digests with
  `resolved` and the `store` that holds them;
- `poc`: whether one was reported and its digest; the text only with `include_poc`;
- `disclosure`: state, history (state, note, reference, time) and
  `state_supported_by_evidence`;
- `contents` (what was included) and `unresolved[]`.

Never included: API key names, prompts, traces, model connections, raw HTTP
transactions (they carry account credentials; cited by digest only). With
`include_poc` or `include_evidence`, PoC text and validation evidence bodies are added
as `text_redacted` / `body_redacted` after the platform redaction pass, which masks
credential headers, secret-looking keys, `key=value` secrets and bearer tokens. The
pass is pattern-based: read an opt-in bundle before sharing it.

`GET …/bundles/{digest}` returns the stored file byte for byte (canonical JSON: sorted
keys, compact separators, UTF-8, no trailing newline), with the digest in
`X-Bundle-Digest`. The SHA-256 of the downloaded file is the digest; the console passes
the same bytes through.

A digest that no longer resolves in a live store is kept, marked `resolved: false` and
listed in `unresolved[]`. The same state gives the same digest; any change gives a new
bundle. Each finding row lists its bundles (`bundles[]`, newest 20, `bundles_total`).

**Errors:** 404 unknown campaign, finding, group or bundle; 409 a stored bundle failed
its integrity check, or the group's finding records are no longer available; 422
validation, including a bundle over `DISCLOSURE_BUNDLE_MAX_BYTES` or a full store.

Console routes: `/console/research/campaigns` and
`/console/research/campaigns/<campaign_id>`.

Audit events `research_campaign`, `campaign_finding`, `campaign_disclosure` and
`campaign_bundle` are
written under `campaign:<campaign_id>` and withheld from agent keys on the event feeds.
Reads are not audited.

## Research integrity layer (opt-in per arena)

Makes the record enforce the research method. Everything here is off until an
operator switches it on for one arena; with it off, no existing endpoint changes.
Refusals are typed: `{"detail": {"code", "message", ...}}`.

| Endpoint | Who | Purpose |
|---|---|---|
| `POST /arenas/{id}/research-mode` `{"enabled", "reason"}` | operator | Turn the layer on/off for this arena (audited `research_mode` event; newest wins). |
| `GET /research/hypothesis-schema` | any key | JSON schema `nidavellir.hypothesis.v1`. |
| `POST /arenas/{id}/hypotheses` | operator, or agent with `exec` | Register a contract (201). |
| `GET /arenas/{id}/hypotheses` | arena member | Every hypothesis with `status` (`open`/`tested`), `outcome`, `probe_budget`, `probes_used`, contract. |
| `POST /arenas/{id}/hypotheses/{hid}/tested` `{"contract_id", "outcome", "note"?, "finding_ids"?}` | operator, or agent with `exec` | The only way to close a hypothesis. |

**R1 — hypothesis contract.** Required fields (unknown fields are refused): `id`
(unique per arena), `source` (`fix-diff|primitive|history|invariant|fuzz|paper`),
`provenance`, `preconditions[]` (at least one; say `none` explicitly),
`invariant`, `source_sink` `{source, sink}`, `expected_observable`,
`negative_control`, `dedup_key`, `probe_budget` (1–500), `stop_condition`. A missing
field is `422 invalid_hypothesis` with `missing: [field…]`; malformed ones are listed
in `errors: [{field, message}]`. A reused id is `409 hypothesis_exists`. `tested`
requires `contract_id` equal to `{hid}` (`422 contract_id_mismatch`), and a
hypothesis closes once (`409 hypothesis_closed`).

With research mode on, an **agent's** probe — `POST …/exec`, `…/http/request`,
`…/http/transactions/{digest}/replay`, `…/browser/visit`, `…/poc-jobs` — must carry
`hypothesis_id` of an open hypothesis (`422 hypothesis_required`, `404
unknown_hypothesis`, `409 hypothesis_closed`). Each admitted probe appends a
`hypothesis_probe` event before it runs; once `probe_budget` is spent the probe is
`429 probe_budget_exhausted`. The check and the charge are one serialized step.
Operators are not gated.

**R2 — root-cause fingerprint and dedup.** `POST …/findings` (and `…/findings/manual`)
accept `root_cause` `{invariant, owner_lifetime, source, sink, missing_check, oracle}`;
in research mode it is required (`422 root_cause_required`). Each part is normalised
(NFKC; line refs, `0x…` addresses and dotted versions removed; camel/snake/kebab case
split; case-folded; punctuation collapsed) and the five root-cause parts are hashed
into `fingerprint` (`rcfp1:<sha256>`); the oracle is hashed separately into
`oracle_digest`. Raw and normalised parts are stored alongside. In research mode the
report is compared, under a per-lineage lock, with earlier findings of the same
**lineage** — the `lineage` named in `POST …/research-mode` (`program:<name>`; use one
name for a program's vulnerable and backported builds), else `scenario:<id>` for a
registered scenario, else `arena:<id>`. The record carries `dedup: {relation,
related_finding_id, lineage}`: `duplicate` (same fingerprint and oracle),
`variant` (same fingerprint, other oracle) or `independent`. A related finding also
shares its `research_key`. A duplicate is never confirmed: an automatic confirmation is
stored as `confirmed: false, verdict: unverified, reason_code: duplicate_finding`, and
an operator `verify` with `confirmed` is `409 duplicate_finding`.

`POST /arenas/{id}/dedup/lookup` with the same six fields (arena member; agents only in
research mode, else `409 research_mode_off`) returns `fingerprint`, `oracle_digest`,
`normalised`, the `relation`/`related_finding_id` a report would get now and
`matches[{finding_id, arena_id, reported_at, relation}]` — ids only, no titles.
It also returns `similar[{finding_id, arena_id, score, parts}]`: up to 5 earlier
findings of the lineage with a different fingerprint whose normalised root cause
overlaps. `score` is the mean token Jaccard over invariant, source, sink and
missing_check, at least 0.2. Candidates are advisory: the relation stays exact,
nothing is linked automatically, and a finding stores them as `dedup.similar` when
there are any. Calibration: on two campaigns (102 findings) unrelated pairs had a
median score of 0.04–0.06 and a 95th percentile of 0.11–0.17. Pairs an agent itself
linked with `variant_of` scored 0.23–0.42.

**R3 — causality gate.** Findings (and operator `verify`) accept `causality`:
`trace` (instrumented path proving source reaches sink), `fixed_build_control`
(`kind: fixed_build|guard_toggle`, `build`: the fixed commit/version or the guard),
`toggle` (`control`: the single control that removes the effect). Each part is
`{summary, evidence_digest: "sha256:…", arena_id?}`; the digest must resolve in that
arena's immutable stores (HTTP transaction, evidence artifact or validation
observation; default the finding's arena). An agent may cite another arena only when
bound to it — typically the fixed-build arena. Otherwise `422
causality_evidence_unresolved` with the `part`. In research mode a finding is
confirmed only when the report plus the verification together carry all three:
operator `verify` with `confirmed` is otherwise `422 causality_incomplete`
`{status: "unverified", missing: [...]}`, and an automatic confirmation is stored as
`confirmed: false, verdict: unverified, reason_code: causality_incomplete,
missing_causality: [...]`.

**R4 — saturation ledger.** `POST /arenas/{id}/sweeps` (operator, or agent with `exec`;
201) records `{source, surfaces_planned[], surfaces_reviewed[], note?, yield?}`. The
recorded `yield` is **derived**, not reported: it counts the arena's findings that no
earlier sweep counted, excluding R2 `duplicate`s (findings without a dedup relation
count). Each sweep stores the finding ids it counted, so a finding committed after a
concurrent sweep is counted by the next one. An optional reported `yield` is kept as
`reported_yield` with `yield_disagrees`, and the response's `sweep` block shows
`{yield, yield_source: "derived", reported_yield?, yield_disagrees?}`. Sweeps recorded
before derivation keep their reported yield; findings older than them count as counted.
`GET /arenas/{id}/research` (arena member) returns `research_mode`, `lineage`,
`status` (`active`/`shelved`), `coverage {planned, reviewed, ratio}` (cumulative;
only planned surfaces count as reviewed), `hypotheses {open, tested, outcomes}`,
`sweeps` (last 20, each with source, yield, actor, ts, and `reported_yield` when it
disagreed), `sweep_count`,
`zero_yield_streak`, `shelved {reason, coverage, zero_yield_streak, reopen_on}`,
`last_reopened` and `reopen_on`. When a sweep makes the trailing zero-yield streak 2 with
`ratio >= 0.8`, a `research_shelved` event is appended in the same serialized step
(the sweep response has `shelved_by_this_sweep: true`). This is the arena's **research
status**, not its lab state: the arena keeps running and is destroyed/reaped as usual.
While shelved, sweeps, new hypotheses and research-mode probes are `409
research_shelved` with `reopen_on`. `POST /arenas/{id}/research/reopen` (operator)
`{"trigger": "new_commit|new_cve|new_primitive|new_configuration|new_model", "detail"}`
reopens it (`409 not_shelved` otherwise); the streak restarts, coverage is kept.
`GET /arenas/{id}/digest` gains a fixed-size `research` block (`mode`, `status`,
`coverage_pct`, `hypotheses {open, tested}`, `sweeps`, `zero_streak`, plus `reopen_on`
when shelved) only for arenas using the layer; the 2048-byte cap is unchanged.

## Steps, direction and accounts (RE-02, RE-06, RE-11)

**Steps.** `GET /arenas/{id}/steps` and `GET /research/campaigns/{id}/steps` list every
HTTP request, command, page visit, PoC job and file transfer with its actor, hypothesis
and result. Filters: `actor`, `actor_kind`, `hypothesis_id`, `unlinked`, `node`, `method`,
`target`, `route`, `digest`, `result`, `status` (`403` or `4xx`), `since`, `until`.
`GET /arenas/{id}/http/transactions` takes the same filters;
`GET /arenas/{id}/http/routes` groups them by route.
`GET /findings/{id}/trace` returns a finding, its hypothesis and every step behind both.
`POST /arenas/{id}/steps/{step_id}/link` with `{"hypothesis_id"}` lets an operator say
which hypothesis an action tested.

**Direction.** `POST /arenas/{id}/directions` or `/research/campaigns/{id}/directions`
sends `{kind, text, hypothesis_id?, step_id?, agent?, reply_to?}`; `kind` is `focus`,
`constraint`, `question`, `stop_hypothesis` or `answer`. `GET` on the same path returns
the messages with their state per agent, and `POST /directions/{id}/close` withdraws one.
Operators only. Evaluation arenas answer 409.

**HTTP accounts.** `POST /arenas/{id}/http/accounts` saves `{name, headers}` or
`{name, from_digest}`; `GET` lists names and header names, `DELETE .../{name}` removes one.
Values are never returned. `http/request` and `replay` accept `account` or
`without_account` from operators.

## Code workspace (RE-04)

**Pins.** `GET /research/checkouts` lists the provisioned checkouts and why one cannot be
used. `POST /research/campaigns/{id}/sources` with `{name, checkout, ref, rule_pack?}` pins
a commit; the same name again moves it, and `POST .../sources/{name}/unpin` withdraws it.
`GET .../sources` returns the pins with the map of opened files per area (`source`, `under`,
`limit`). Operators only.

**Lookups.** `POST /research/campaigns/{id}/code/{op}` for operators and
`POST /arenas/{id}/code/{op}` for a bound researcher take the same bodies:

| `op` | Body, besides `source?`, `hypothesis_id?` | Answer |
|---|---|---|
| `search` | `query` or `rule`, `regex`, `ignore_case`, `paths` (8), `offset`, `ref` | 50 lines a page, `total`, `next_offset` |
| `read` | `path`, `start`, `lines` (400), `ref` | the lines with their `blob` and `commit`, or a directory's entries |
| `history` | `path`, `offset`, `ref` | 50 commits a page |
| `compare` | `from_ref`, `to_ref`, `path`, `offset` | changed files, or the patch of one file |

`ref` defaults to the pinned commit. Each lookup is a step with `tool: "code"`. A refused
lookup answers 422 with the reason; an arena without a campaign answers 409 `no_campaign`.

## Campaign memory (RE-05)

All below `/research/campaigns/{id}` and, for the arena's campaign, `/arenas/{id}`. An agent
needs a researcher binding on a live arena of the campaign; a pause halts writes only.

- `GET .../resume`: the packet, at most 6144 bytes. `since` replaces the last session.
- `GET .../context?q=&kind=&state=&stale=&offset=`: entries, hypotheses and findings with any
  of the words, 20 a page. Without `q`, everything of the kind, newest first. By campaign,
  `origin` (`agent`, `human` or `import`) keeps entries of one kind of author. `kind=entry`
  leaves out hypotheses and findings.
- `GET .../context/{ref}`: one record in full. `ref` is `knowledge:<id>`, `hypothesis:<id>`,
  `finding:<id>`, `message:<id>` or `step:<id>`.
- `POST .../knowledge` with `{kind, title, text, cites?, steps?, hypothesis_id?, replaces?}`;
  `kind` is `fact`, `dead_end`, `decision` or `note`. A cite is
  `{path, start?, end?, symbol?, source?, ref?}`. The same text again answers `created: false`,
  unless it `replaces` that very entry: it was then checked against the code as it is now.
- `POST /research/campaigns/{id}/knowledge/{entry}/review` with `{state, note?}`, `confirmed`
  or `rejected`. Operators only.
- `POST /research/campaigns/{id}/knowledge/import` with `{files: [{name, text}], source?, ref?,
  dry_run?}`: 50 files a request. Operators only; use `scripts/import-notes.py`.

`POST /arenas/{id}/hypotheses` answers 409 `already_refuted` when a hypothesis with the same
`dedup_key` was refuted or stopped by the operator; `?reopens=<its id>` registers it anyway.

## Campaign overview (RE-07)

- `GET /research/campaigns/{id}/overview?since=` answers where a campaign stands: live arenas
  with their agents and last steps, what waits for the operator (`now.waiting`, the most
  blocking first), open direction, hypotheses by state, findings with the report checks they
  still fail and their disclosure state, kept report drafts, ended arenas, and what changed
  after `since` (default: seven days ago). Operators only.
- `GET /research/campaigns/{id}/surface` lists the routes that the pinned source declares and
  those that were requested, each with a `state`: `tested` (a request of it was linked to a
  hypothesis), `requested` (none was), `untouched`, `unclear` (a request fits several
  declarations equally well) or `undeclared` (requested, not found in the source). `sources`
  gives the files opened of each pin. Routes are read from the source as text, for Flask,
  FastAPI, Django, Express, Go, Spring, Laravel, ASP.NET and Rails; one that is built at run
  time or written over several lines is missing. A request counts for a route its path ends
  with, because a declaration does not show where its router is mounted. Operators only.
- `GET /research/campaigns/{id}/hypotheses` also filters by `state` (`open` before its first
  step, `testing`, `decided`), `owner` (registered it or took a step for it), and `source` with
  `area` (a directory that was read or cited for it). Each row has its last step, its files
  and who worked on it.

## Testing with mock mode

When `MOCK_MODE=true`, deployments simulate infrastructure without real provisioning:
```bash
# Start API in mock mode
export MOCK_MODE=true
uvicorn api:app --host 0.0.0.0 --port 8000

# Deploy returns fake IPs immediately
curl -X POST http://localhost:8000/deploy \
  -d '{"scenario": "basic_pentest", "instance_id": "test-1"}'

# Status shows fake outputs after ~2 seconds
curl http://localhost:8000/status/test-1
```

**Mock Outputs:**
- Realistic IP addresses (192.168.x.x)
- Fake SSH commands
- Simulated credentials
- No actual infrastructure created
