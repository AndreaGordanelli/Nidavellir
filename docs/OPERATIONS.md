# Setup & Operations

Detailed run/operate notes. For what Nidavellir is and the roadmap, see the
[top-level README](../README.md).

## Run the stack (Docker, recommended)

Confined PoC execution requires the trusted image built by `make build-poc-runner`
(also built by the main Compose project). Workers refuse to pull an image during
PoC execution and create containers using the resolved local image ID. Keep the
worker and beat services running for execution and cleanup recovery. Configure
`SECRETS_ENCRYPTION_KEY` to protect persisted source and results.

`make verify-nv03-live` runs a dedicated PostgreSQL/Redis/API/worker/console/MCP
stack on ports 18003, 15003 and 19003. It tests target access, network/relay denial,
resource limits, interruption recovery, reset races and retained evidence, then
removes its own labelled resources. `make release-check` is the pinned Python 3.11
SQLite/PostgreSQL gate; `make verify-nv02-live` verifies reset compatibility.

Default admission limits are two jobs per arena and eight globally, configured by
`NIDAVELLIR_POC_MAX_ARENA_JOBS` and `NIDAVELLIR_POC_MAX_GLOBAL_JOBS`. Failed cleanup
retains its slot and is retried by the reaper. These per-job limits do not implement
NV-04's planned aggregate engagement budgets. Docker containers share the host
kernel; this feature is for local research, not VM-grade hostile multitenancy.

The dev stack runs everything — orchestrator, worker, Redis, console — in Docker,
with **mock mode pinned** and live source reload. No `.env` required.

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build
# Console: http://localhost:5000   (login: admin / nidavellir)
# API:     http://localhost:8000   (header: X-API-Key: dev-insecure-key)
docker compose -f docker-compose.yml -f docker-compose.dev.yml down   # stop
```

`make check` runs the fast host gate (ruff + source-only Bandit + hermetic pytest +
readiness smoke) and requires Python 3.11. The reproducible clean-checkout release gate is:

```bash
make release-check
```

It builds a clean `python:3.11.14-slim-bookworm` verifier from
`requirements-lock.txt`, runs lint/security,
the SQLite suite and migration/API/UI/MCP readiness smoke, then repeats the test
suite against a disposable PostgreSQL 16 service. Live Docker-provider tests and
the OpenTofu integration test are marked `integration` and explicitly excluded;
run them separately with `make test-integration` on a suitably provisioned host.

The service images install the same versions: each build context holds a copy of the
lock as `constraints.txt`. After changing the lock, run `make sync-constraints`; a test
fails when a copy differs. The *Dependency audit* workflow checks the Python lock and the
console's npm lock for known advisories weekly and whenever either changes.

NV-02 has a separate destructive-to-its-own-project live acceptance gate:

```bash
make verify-nv02-live
```

It uses `compose/acceptance/nv02.yml`, host ports 18000/15000, disposable PostgreSQL
and named volumes, and a synthetic local HTTP fixture. It deploys and mutates the
fixture, resets it twice from an immutable image identity, checks retained evidence,
kills the dedicated worker during another deployment, withholds the worker from a
queued teardown, verifies reaper cleanup for both interruption paths, and then removes
only the isolated `nidavellir-nv02` project. It never prunes Docker or
touches arenas from another project. The Docker socket is mounted only into the
dedicated orchestrator and worker because the live docker-local provider requires it.

## Deployment modes

The provider is chosen per request or by the worker's environment:

| Mode | Set | Result |
|------|-----|--------|
| **Mock** | `MOCK_MODE=true` | Fake outputs, instant — demoable with no infrastructure. |
| **Container** | `MOCK_MODE=false`, `RANGE_PROVIDER=docker-local`, mount the Docker socket | Real per-arena container topologies on the local daemon (seconds, zero cloud cost). |
| **Local VMs (libvirt)** | `MOCK_MODE=false`, `RANGE_PROVIDER=libvirt` + libvirtd/KVM in the worker | Real per-arena **VMs on the local host** (KVM) via the `nodes[]` libvirt OpenTofu module — vm-class arenas with no cloud account. Prereqs below. |
| **OpenStack / AWS** | `MOCK_MODE=false` + provider credentials | Real VMs via the generic `nodes[]` Terraform/OpenTofu modules. |

> **Local VMs (libvirt) — status & prereqs.** The `libvirt` provider compiles a
> vm-class scenario to the `terraform-libvirt` module (one isolated libvirt network
> per segment → no egress by construction; one domain per node) and is
> schema-validated against `dmacvicar/libvirt` 0.7.6. Going live needs, in the
> worker: **qemu-kvm + libvirtd** (running, with `/dev/kvm` passed into the worker
> and the libvirt group), the **terraform-provider-libvirt** plugin, and a base
> cloud image (`LIBVIRT_BASE_IMAGE`). Not yet implemented (parity with the
> OpenStack/AWS VM drivers): `exec_in_node` (agent commands — needs SSH/guest-agent)
> and setup-egress toggling. So libvirt arenas currently **deploy/destroy** but are
> not yet agent-drivable. Design + roadmap: `.agent/research/local-vm-provider-qemu.md`.

Egress containment is **default-on** for locked arenas (a node cannot reach the
internet); opt out per scenario with `requires.egress: open`. See
[`SECURITY.md`](SECURITY.md).

## Run the services manually (without Docker)

Four processes — Redis, the Celery worker, the FastAPI orchestrator, the Flask console:

```bash
# 0. Prereqs: Python 3.11 (pinned in .python-version), Redis,
#    OpenTofu/Terraform only for VM providers
mkdir -p data runs cache/terraform-plugins keys
redis-server &   # or: docker run -d -p 6379:6379 redis:alpine

# 1. Worker
cd cyber-range/services/scenario-orchestrator
pip install -r requirements.txt
MOCK_MODE=true celery -A tasks worker --loglevel=info --concurrency=3 &

# 2. Orchestrator API
MOCK_MODE=true uvicorn api:app --host 0.0.0.0 --port 8000 &

# 3. Console
cd ../../webui
pip install -r requirements.txt
ORCHESTRATOR_URL=http://localhost:8000 python3 app.py
```

## Configuration

Key environment variables (see [`.env.example`](../.env.example)):

| Variable | Purpose |
|----------|---------|
| `MOCK_MODE` | `true` short-circuits provisioning with fake outputs. |
| `RANGE_PROVIDER` | Default backend: `mock` \| `docker-local` \| `openstack` \| `aws`. |
| `NIDAVELLIR_API_KEY` | Bootstrap operator/admin API key for the orchestrator. |
| `ORCHESTRATOR_URL` / `ORCHESTRATOR_API_KEY` | Console → orchestrator address + key. |
| `SECRETS_ENCRYPTION_KEY` | Fernet key encrypting arena outputs / the BYO-model key at rest. |
| `NIDAVELLIR_ALLOW_SOURCE_BUILD` | Opt-in to building SUT workloads from source (off by default). |
| `WEBUI_USERNAME` / `WEBUI_PASSWORD` | Console login. |

## Telemetry (OBS-07)

- **Logs.** The API, worker and gateway write one JSON object per line
  (`NIDAVELLIR_LOG_FORMAT=text` for plain lines) with `request_id`, and `arena_id`,
  `actor` or `route` when known. The API accepts a well-formed `X-Request-ID` or
  mints one, returns it on every response, and Celery tasks log the ID of the
  request that enqueued them. Each gateway tool call sends its own
  `X-Request-ID: gw-<span id>`.
- **Metrics.** `GET /metrics` on the orchestrator, in Prometheus text format, for an
  operator/admin key or `Authorization: Bearer $NIDAVELLIR_METRICS_TOKEN`:
  request latency by route template (`nidavellir_http_request_duration_seconds`),
  Celery queue depth, task duration by task, deploy/destroy duration, arenas by
  state, budget refusals, validator verdicts and reaper actions.
- **Traces.** Spans are always stored in the database (`GET /arenas/{id}/spans`).
  Set `OTEL_EXPORTER_OTLP_ENDPOINT` (for example `http://otel-collector:4318`) to also
  send them, batched, to `<endpoint>/v1/traces` as OTLP/HTTP JSON; previews are
  already redacted. Leave it empty to keep export off.
- **Replay and export.** A finished arena keeps its timeline: open **Agent live view**
  to step through it (play, pause, step, speed) with findings and verdicts marked on
  the spans that produced them. **Export trace**, or
  `scripts/nv-trace-export.py <arena_id> -o trace.otlp.json`, writes the run as one
  OTLP trace for Jaeger, Tempo or Phoenix.

## Chat notifications

A message in Slack or Discord when an agent asks a question, when an agent reports a
finding, and when an arena is about to end. Off by default, because it sends data outside
the stack.

1. Create an incoming webhook in Slack (`https://hooks.slack.com/services/…`) or Discord
   (`https://discord.com/api/webhooks/…`). No other address is accepted.
2. Put it in `.env` as `NIDAVELLIR_NOTIFY_WEBHOOK_URL`, and the address of your console as
   `NIDAVELLIR_CONSOLE_URL` if messages should carry a link. Whoever has the webhook URL
   can post to the channel, so keep it as you keep a password.
3. Restart the stack, then send a test message:
   `docker compose exec worker python -m notifications`.

A message holds the arena ID, how many questions or findings there are, and the link. It
never holds the question, the finding's title or severity, or anything from the target.
Several of one kind within 15 seconds arrive as one message. Evaluation arenas and findings
an operator records send nothing.

`NIDAVELLIR_NOTIFY_EXPIRY_MINUTES` (default 30, 0 for never) sets how early the last
message comes, for the lease or the arena's time budget, whichever ends first. The reaper
checks every `REAPER_INTERVAL_SECONDS`, so the message can be that much later. An arena
that is extended is announced again.

Delivery is best effort: five more attempts while the service is unreachable or refuses for
rate, then the message is dropped and the worker logs it. The worker connects directly
and ignores proxy settings. The console stays the record.

## The console

- **Home** — live engagements, findings awaiting a verdict, failed runs and
  containment warnings, provider/capacity health, and source-split activity.
- **Engagements** — running and archived engagements, plus **New engagement**:
  purpose · source · participants · time box, then the builder for predefined,
  custom, generated, Vulhub, Git, OCI, or local-bundle paths.
- **Evaluations** — reserved for the repeated-trial workbench (E1–E5); the route
  exists, its durable records do not yet.
- **Library** — Challenges (scenario packs with machines + topology preview);
  Targets and Agents are reserved for the target and agent-build registries.
- **Activity** — cross-engagement Findings and Evidence indexes, connected BYO
  agents by stance and arena, and the append-only audit trail split by source.
- **Administration** — settings and model connection (BYO key); providers and
  security are reserved destinations.

Opening an engagement gives the **workspace**: Overview · Live · Target ·
Findings · Evidence · Changes · Agent · Trace · Score · Infrastructure, with only
the applicable tabs shown and the active tab in the URL (`#findings` deep-links).
Live state, audit events, agent actions, findings, and monitor signals stream over
SSE. A destroyed arena stays open as a read-only record: no live actions, but its
findings, evidence, score, and trace remain reviewable.

## Operations page (UX-14)

**Cyber Range → Operations** (`/console/operations`, operators) shows, refreshed
every 15 seconds: whether the platform is ready, the worker heartbeat, the task
queue depth, running confined PoC jobs, each dependency, the database migration
revision, store sizes, and the labelled Docker resources of every arena.

- A stopped worker shows as **No heartbeat** once its beat expires (three
  missed beats, 45 s by default).
- **Reclaim** removes what a destroyed (or failed) arena left behind. Resources
  of an arena this installation has no record of are listed as *Not known here*
  and never reclaimed from the page: on a shared Docker host they may be another
  installation's live arena. Remove those from the installation that owns them.
- **Last backup**: backups are taken on the host (`scripts/backup.sh`). To show
  the latest one, mount the backup directory read-only into the orchestrator and
  set `NIDAVELLIR_BACKUP_DIR` to that path.

## Campaign sources (RE-04)

A campaign pins commits of Git checkouts that the operator provisions. Put one **full**
clone per subdirectory of a host directory and name that directory in `.env`:

```
RESEARCH_SOURCES_HOST_DIR=/srv/research/sources     # holds /srv/research/sources/<name>/.git
```

- Recreate the API container once after setting it. New subdirectories and new commits
  appear without a restart.
- To follow the target, run `git fetch` in the clone yourself, then pin the new commit on
  the campaign's Code page. No service clones, fetches or writes.
- Refused: links, worktrees, and clones made with `--shared` or `--reference`, because
  they read objects from elsewhere. `git clone <url>` gives a usable one.
- The checkout of source review (below) can be pinned too, as `research-repo`.
- Keep the directory outside `data/`, `runs/`, `keys/` and `traces/`, or backups grow by it.

## Importing notes into a campaign (RE-05)

`scripts/import-notes.py` sends the Markdown files below a directory to the orchestrator, from
the host that holds them. It changes no note and prints names and counts only.

1. Back up first: events are append-only, so an import can be rejected entry by entry but not
   removed.
2. If the notes name source files, pin that source on the campaign's Code page.
3. Dry run. `--ref` is the revision the notes were written about; leave out `--source` and
   `--ref` when they name no code. `--exclude` takes a glob and can be repeated.

```
read -rs NIDAVELLIR_API_KEY && export NIDAVELLIR_API_KEY     # an operator key
scripts/import-notes.py /srv/notes --campaign <id> --source app --ref v1.0
```

4. Read the counts per file, then run the same line with `--write`. Running it again adds only
   what is new.

- Each section with text of its own becomes one unconfirmed entry with its file and heading.
  Sections below a heading that starts with "Dead end", "Refuted", "Ruled out" or "Negative
  result" are filed as dead ends, everything else as notes.
- Every agent that researches in this campaign can read what is imported.
- Values that look like credentials (`password: ...`) are masked before they are stored.
- While a batch of 50 files is recorded, other changes to the same campaign wait, a few seconds.

## Source review checkout (UI-R4)

Source review reads one Git checkout that the operator provisions; no service clones,
fetches or writes it. The API validates refs when a session is created and the worker
captures the inventory, so `docker-compose.yml` mounts the same host directory
read-only at `/research/repo` in **both** and sets `RESEARCH_REPO_DIR` to it. Set the
host path in `.env`:

```
RESEARCH_REPO_HOST_DIR=/srv/research/paperless-ngx
RESEARCH_REPO_LABEL=paperless-ngx     # optional, at most 64 printable characters
```

- Unset, the mount is `cyber-range/infra/no-research-repo`, which is not a repository:
  research queries and session creation answer "research repository is not
  provisioned". Recreate the API and worker containers after changing the path.
- Keep the checkout outside `data/`, `runs/`, `keys/` and `traces/`, or the NV-10
  backup would archive it.
- Verified with `docker compose config` for the base, dev and prod files only; the
  base stack has not been started with a checkout mounted. The acceptance stack
  (`compose/acceptance/ui-r4.yml`) used the same mount point.
- If only the API had the mount, a session would be created and its capture would
  fail with `repository-unavailable`.
- The checkout is usually owned by a host user, not the container user. The service's
  Git calls ignore global Git config and name only `RESEARCH_REPO_DIR` as a safe
  directory; hooks, helpers, external diff and transports stay disabled.
- Snapshots live in `data/source-review-snapshots/` and are part of the NV-10 backup.
  Captured sessions keep working when the checkout is later removed or replaced.
- Caps: `SOURCE_REVIEW_SNAPSHOT_MAX_BYTES` (64 MiB each) and
  `SOURCE_REVIEW_STORE_MAX_BYTES` (1 GiB in total). Nothing deletes snapshots.
- A capture whose worker is killed outright records no outcome. The reaper (the `beat`
  service must be running) then fails the session; create a new one afterwards.
  - Started by a worker, no outcome `SOURCE_REVIEW_CAPTURE_LOST_SECONDS` after the
    latest start (default 2100, never below 1920; the task's hard limit is 1860):
    `capture-lost`. Also when it is still being restarted three such windows after its
    first start.
  - Never started by any worker `SOURCE_REVIEW_CAPTURE_QUEUED_SECONDS` after creation
    (default 21600): `capture-not-started`. A capture waiting in a long queue is
    otherwise left alone.

## Offline research and evaluation recovery (NV-10)

Stop the API, worker, beat, web UI and MCP gateway before backup. Leave PostgreSQL
running for the maintenance command; no other process may write the database or
the `data`, `runs`, `keys` and `traces` volumes. The command rejects live arenas
and unfinished evaluations. Put the bundle outside those volumes, set a private
passphrase of at least 16 characters in `NIDAVELLIR_RECOVERY_PASSPHRASE`, and run
`python recovery.py backup /secure/backup.nvr --root /app` in the orchestrator
image with the same database URL and all four volumes mounted. The bundle is
versioned and AES-GCM encrypted; its manifest contains file digests, complete
database rows and a schema fingerprint. Keep a second copy outside the host.

For recovery, create a clean installation at the same schema revision, leave
all application writers stopped, then run `python recovery.py restore
/secure/backup.nvr --root /app` with the new installation's database URL and
empty state volumes. Restore validates authentication, schema, digests, content
addresses, event references and evaluation links before installation. It refuses
a populated database or state volume; a newly initialized SQLite database file
inside `data/` is allowed. The protected encryption key is recovered
to `/app/keys/recovery.env` (mode 0600); load its `SECRETS_ENCRYPTION_KEY` into
the API and worker environment before starting them. Keep the bundle passphrase
separate from the bundle. Restore does not load external OCI images: a pinned
fixture image must still be available by digest or rebuilt from its immutable
target inputs before replay.

Use `python recovery.py share /secure/backup.nvr --output /secure/share.json`
for a separate aggregate-only report. It contains counts, no raw evidence,
traces, identities, configuration or secrets. Do not distribute the full
recovery bundle as a share export. Archived deployments containing research
events or referenced by evaluations are retained by the record deletion API;
teardown only reclaims live infrastructure.

## Connect your agent & review the engagement

Open an active arena and go to **Agent access**. Under **Connect your agent app**,
name the agent, pick a stance and choose **Create agent key**: the console mints a
`role=agent` key bound only to this arena in that stance and shows it once. Copy the
configuration for your client (Claude Code `.mcp.json`, Claude Desktop / Cursor /
Windsurf, opencode or Codex) and start the client; it launches its own gateway with
Docker over stdio. The indicator turns from *Waiting for agent* to *Connected* when
the agent announces its session. Tell it to work the arena (pass the `arena_id`);
every tool call appears in the event trace, and **Live bindings** can Pause or Revoke
it. Keys made with `auth.py create-key <name> agent` can still be authorized by name
under **Position an agent**, and a shared HTTP gateway is described under *Advanced*.

The **Findings** tab lists what the agent submitted plus any operator-entered
findings. For each, **confirm** or **refute** it — an operator *confirmed* is
authoritative and counts toward the score (it flips the `verified_exploit` milestone),
which closes the gap for real web vulns a deterministic validator can't auto-prove.
**Benchmark** arenas show the scored manifest/challenges; **discovery / SUT** arenas
drop the gamified scoring and show findings + crash-oracle signals + your verdicts.

## Long-running research campaigns

`scripts/research-supervisor.sh` re-runs one BYO research agent on one campaign
directory (holding `BRIEF.md`, `hypotheses.md`, `log.md`) in bounded cycles:

```bash
NV_RESEARCH_AGENT='<agent CLI and its flags>' \
NV_RESEARCH_ENV_FILE=.env \
  scripts/research-supervisor.sh <campaign-dir> 3   # 3 h lifetime, 3 h per-cycle limit
```

The prompt is the current `BRIEF.md` plus standing rules (`NV_RESEARCH_SUFFIX`
replaces them). Agent output goes to `run.log`. Every cycle marker in `log.md`
records the brief's digest and modification time, the agent's real exit status
and why the cycle ended (`exit`, `timeout`, `apply-now`).

- **Brief changes apply at the next cycle.** Cycles end when the agent stops (in
  the 2026-11 campaigns about 20–30 min median, about an hour at p90). An edit made
  mid-cycle is noted in `log.md` with the latest pickup time.
- `touch <campaign-dir>/APPLY_NOW` ends the running cycle now. The next cycle starts
  with the current brief after the usual pause.
- `touch <campaign-dir>/STOP` ends the supervisor after the running cycle.
- One supervisor per campaign directory (a lock file refuses a second).

### How many arenas a host holds

Standing research arenas are memory-heavy. A Java CMS victim alone has been
OOM-killed at 1 GiB and runs at 2.5 GiB. On a 16 GB host shared with other
services, two standing arenas proved to be the practical limit. Before starting
another, read `GET /system/capacity`: live arenas, host memory available, and the
memory limits of each live arena (`fits_another` compares the two). To make the
limit binding, set `ARENA_MAX_LIVE` (for example `2`) in `.env` and recreate the
orchestrator. New arenas past it are refused with `429 arena_ceiling`; resets of an
existing arena are not.

## Built-in scenarios

| Scenario | Provider | Notes |
|----------|----------|-------|
| `container_web_pentest` | container | DVWA web target + Kali foothold on one segment. |
| `software_under_test` | container | OWASP Juice Shop stood up in a gated setup phase, then pentested. |
| `basic_pentest` | vm | Victim + Kali + monitor trio (legacy VM range). |
| `random_vulnhub` | container | Catalog-selected target + foothold. Import real CVE envs via `POST /scenarios/import/vulhub` ([Vulhub](https://github.com/vulhub/vulhub)). |

More detail: [`API.md`](API.md) · [`SCENARIOS.md`](SCENARIOS.md) · [`adr/`](adr/).
