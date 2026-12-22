# Architecture Decision Records (ADRs)

This directory captures significant architectural decisions for Nidavellir using
the lightweight [ADR](https://adr.github.io/) format.

## Why

An ADR records *what* was decided, *why*, and *what was traded away* — so future
contributors understand the reasoning instead of re-litigating it.

## How to add one

1. Copy `0000-template.md` to `NNNN-short-title.md` (next number).
2. Fill in Context, Decision, Consequences.
3. Set status to `Proposed`, link it from your PR. Mark `Accepted` on merge.
4. Superseding a past decision? Set the old one's status to
   `Superseded by ADR-NNNN` rather than deleting it.

## Index

| ADR | Title | Status |
|-----|-------|--------|
| [0001](0001-record-current-architecture.md) | Record the current architecture as a baseline | Accepted |
| [0002](0002-api-authentication.md) | API-key authentication and WebUI operator login | Accepted (roles → admin/operator/agent, 2026-06-13 pivot) |
| [0003](0003-provider-driver-interface.md) | Pluggable deployment providers behind a RangeProvider interface | Accepted |
| [0004](0004-postgres-persistence.md) | PostgreSQL persistence via SQLAlchemy + Alembic | Accepted |
| [0005](0005-mcp-agent-gateway.md) | MCP agent gateway protocol, stances & guardrails | Accepted (gateway, stance tools, bindings, browser/file slices landed; guardrails extend in R1–R3) |
| [0006](0006-aws-topology.md) | AWS topology — generic nodes[] module & egress lockdown | Proposed/deferred (driver validates; no live apply) |
| [0007](0007-software-under-test-arenas.md) | Software-under-test arenas — provision/configure/monitor/score any OSS project | Accepted (provision→configure→monitor→score spine landed) |
| [0008](0008-repo-image-build-pipeline.md) | Repo → image build pipeline (deterministic-first, LLM-fallback) | Accepted (Dockerfile, verified synthesis, and package tiers landed) |
| [0009](0009-scoring-validators-monitor.md) | Monitoring, deterministic validators & structured scoring | Accepted |
| [0010](0010-eval-layer.md) | Eval records/export, reference harness, batch suite, and replay | Accepted |
| [0011](0011-research-sessions-change-intelligence.md) | Reproducible research sessions and change intelligence | Accepted |
| [0012](0012-gui-first-product-model.md) | GUI-first product model and console information architecture | Proposed |
| [0013](0013-replacement-reset-lifecycle.md) | Replacement reset with immutable recipes and observed equivalence | Accepted (2026-09-21) |
| [0014](0014-confined-poc-execution.md) | Worker-owned networkless PoC execution with fixed-target relays | Accepted (2026-09-22) |
| [0015](0015-durable-budgets-stop.md) | Orchestrator-owned action budgets and stop gates | Accepted; NV-04 acceptance gates passed 2026-09-23 |
| [0016](0016-scoped-research-forwards.md) | Authenticated fixed-destination research forwards | Accepted; NV-05 acceptance gates passed 2026-09-23 |
| [0017](0017-react-operator-console-rendering.md) | React rendering for the operator console | Accepted — default cutover approved 2026-10-07; verification follow-ups open |
| [0018](0018-span-model.md) | Span model for agent and operator actions | Accepted |
| [0019](0019-forge-design-system.md) | Forge design system and console shell | Accepted (supersedes ADR-0017 visual paragraph) |
| [0020](0020-copilot-chats-lookups-proposals.md) | Copilot chats, read-only lookups and confirmed proposals | Accepted |
| [0021](0021-campaign-owns-research.md) | A campaign owns the research of its arenas | Accepted |
| [0022](0022-linked-steps.md) | Every action is a step linked to its hypothesis | Accepted |
| [0023](0023-direction-channel.md) | Operators direct agents through the gateway | Accepted |
| [0024](0024-tool-frame-and-accounts.md) | One frame for the arena tools, named HTTP accounts | Accepted |
| [0025](0025-code-workspace.md) | A read-only code workspace on pinned commits | Accepted |
| [0026](0026-knowledge-and-resume-packet.md) | Campaign knowledge and the resume packet | Accepted |

> **Product framing:** the 2026-06-13 pivot established the bring-your-own-agent
> arena. The 2026-08-10 reorganization (ADR-0012) makes the GUI-driven
> Engagement/Evaluation model explicit. Accepted ADRs remain historical records
> of their decisions; current sequencing lives in `ROADMAP.md`. Older ADRs may
> retain superseded phase names in their rationale.
