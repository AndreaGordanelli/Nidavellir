# Research engine plan

Date: 2026-12-22. Status: approved by the operator on 2026-12-22, with all four
recommendations under *Decisions*.
Task IDs below are registered in `TODO.md`, which stays the canonical queue.

## Goal

Nidavellir keeps the context of a long research effort over one codebase, and lets a human
and an agent work on it as one line of work: same hypotheses, same tools, same record.

Benchmark and Cyber Range are later consumers of the same engine. They stay in the tree and
under the release gate, and get no new features until this plan is accepted as done.

## What the record shows

Use of the platform in long research campaigns was measured before this plan. The figures are kept
with the operator's records, not in this public repository. In short:

- The long-term memory of a campaign lived in notes outside the platform.
- Hypotheses were split over disposable arenas.
- The console was watched, not worked in, and findings waited without an operator verdict.
- The link from a request to its hypothesis was not kept in the events.
- Agents spent many calls polling PoC jobs, had reports refused for format after the work was done,
  and learned their limits by hitting them.

Causes found in the code:

- `/arenas/{id}/hypotheses`, the ledger, findings and research mode are keyed by arena. Only
  deduplication crosses arenas, through a free-text lineage.
- The digest (2 KB) reports counts and titles. It cannot say what was refuted, or why.
- The code tools are operator-only, read one configured checkout, and `sibling_search` parses
  Python with Django and Paperless rules. They gave no help on a Java or a Go target.
- The only way to redirect an agent is to edit a brief file and wait for the next cycle.
- The console has no hypothesis page. Verdict marks on the timeline are the only trace.
- The HTTP ledger lists 25 rows a page with no filter, and reads every manifest on disk for
  each page.

## Design

### One owner: the campaign

A campaign already groups findings and disclosure. It becomes the owner of the research; an
arena becomes a place where some of it ran. No second "project" concept is added.

```
Campaign
 ├─ Source revisions   pinned commits of the target
 ├─ Direction          what the operator wants now, and standing constraints
 ├─ Hypotheses         claim, control, budget, outcome
 │    └─ Steps         HTTP, exec, browser, PoC, code reads; by a human or an agent
 │         └─ Evidence transaction, artifact or job digest
 ├─ Knowledge          facts, dead ends, decisions; each anchored to code or evidence
 ├─ Findings           write-up, verdict, disclosure state
 └─ Arenas             disposable; many over the campaign's life
```

The append-only events stay the audit record. Campaign, hypothesis, step, knowledge and
finding rows become tables, so they can be joined, filtered and paged.

### One line of work

```
Direct  →  Hypothesise  →  Test  →  Decide  →  Report
 human      either         either   human      agent drafts, human sends
```

Every console page and every agent tool belongs to one of these steps. A hypothesis is the
unit of hand-over: either side can open one, take it, and continue the other's steps.

### Context that survives

An agent starts from a **resume packet** built by rule, with no model call:

1. Direction and constraints.
2. What changed since this agent's last session.
3. Open hypotheses, with the last step and the budget left.
4. Dead ends and facts near the current focus.
5. Findings, and what each still needs.

The packet has a hard byte cap (start at 6 KB) and carries identifiers. Two reads go deeper:
`context_search` and `context_get`. Nothing is cut silently.

Knowledge entries cite code as commit, path, symbol, line range and blob hash. When a new
revision is pinned, entries whose blob changed are marked **stale**, not deleted. That is what
makes the memory usable over months of a moving codebase.

Entries written by an agent are claims until an operator confirms them, and are always
delivered as data, never as instructions: target content can reach them.

## Work

One issue, branch and PR per task. Each ends usable.

### Phase 1 — Foundation

**RE-01 Campaign owns the research.** ADR and migration. Arenas join a campaign at launch;
hypotheses, sweeps, findings and research mode resolve through it. Existing arenas are imported
by their recorded lineage, and those without one are left unassigned and listed. Covers the
findings half of TB-01; bindings follow in the same phase.
*Accept:* destroy an arena, deploy another in the same campaign, and every hypothesis, finding
and budget is still there and usable. Import is repeatable and changes no recorded event.

**RE-02 Every step is linked.** Each action stores actor, campaign, arena, hypothesis and the
digest or job it produced. HTTP ledger metadata moves to an indexed table; bodies stay in the
content store. Existing transactions are backfilled, and those whose hypothesis cannot be
recovered say so.
*Accept:* from any finding, reach its hypothesis and each step in one query. A filtered ledger
page over 12,000 transactions returns within 150 ms p95.

**RE-03 Fewer wasted calls.**
- `submit_poc` and `poc_result` accept a bounded wait.
- `report_finding` saves a draft first and returns the gaps as a list. Confirmation stays as
  strict as today.
- Allowed values and limits appear in the tool descriptions.
- Each probe answer carries the budget left on its hypothesis.

*Accept:* on a scripted run, at most 2 PoC reads per job, and no finding text lost to a format
error.

### Phase 2 — Context over the codebase

**RE-04 Code workspace for any language.** A campaign pins one or more read-only checkouts.
Agent and human get the same tools: search, read a range, file history, compare revisions. The
Django classifiers become an optional rule pack. Reads count towards a map of files examined,
labelled as "opened through Nidavellir", because an agent may also read source elsewhere.
*Accept:* the same workflow passes on a Java, a Go and a Python target. No clone, fetch or write
from the service.

**RE-05 Knowledge and resume packet.** `remember`, `context_resume`, `context_search`,
`context_get`; staleness by blob hash; the current digest becomes a view of the packet. Includes
an importer for existing Markdown notes: entries arrive as unconfirmed, with their source file.
*Accept:* a fresh agent with only the campaign ID names the current focus, the open hypotheses
and the relevant dead ends, and does not re-register a refuted one.

### Phase 3 — Human and agent on the same line

**RE-06 Direction channel.** The operator sends a focus, constraint, question or "stop this
hypothesis" from any page. The gateway attaches it to the agent's next tool result and to the
resume packet. States shown: sent, delivered, acknowledged, done. The agent can ask a question
without blocking its other work. Only operator messages use this channel.
*Accept:* a message reaches a working agent at its next gateway call, with no restart and no
edited file.

**RE-07 Campaign page.** The research home, in the order of the line:
- *Now:* who is working on what, and what waits for you.
- *Direction:* current focus, constraints, open questions.
- *Hypotheses:* open, testing, decided; filter by owner and code area.
- *Code:* areas examined, untouched and stale.
- *Findings and disclosure:* what each still needs.

*Accept:* after a week away, the operator can answer "where are we and what do I do next" from
this page alone.

**RE-08 Hypothesis page and decision queue.** Claim, control, steps by both actors, evidence and
knowledge on one page. The operator can open, take over, hand back, stop or decide. The queue
shows the action and its control side by side, and asks for confirm, refute or "needs this check".
*Accept:* decide a finding without leaving the page. A hypothesis moves human to agent and back
with its history intact.

**RE-09 Arena life and rechecks.** Closes PLAT-R7 and PLAT-R8. At expiry, a research arena is
stopped and kept for a set period, not destroyed, and the operator is warned before. "Recheck on
a clean arena" deploys from the campaign's allowlist, within the live-arena limit.
*Accept:* an unattended expiry loses nothing. A recheck request is answered or refused with a
reason, never left waiting.

### Phase 4 — Tools for human observation and action

**RE-10 Shared tool frame.** All tools get the same three parts:

- **Log:** every operation of this tool, by human and agent, live. Filter by actor, hypothesis,
  target, result and time.
- **Detail:** full input and output, readable first, raw on request.
- **Act:** run, repeat with edits, and take over the agent's operation.

And the same four actions on any row: *link to hypothesis*, *use as evidence*, *compare*, *send to
agent*. The selected hypothesis stays selected from tool to tool.

| Task | Tool | Today | Adds |
|---|---|---|---|
| RE-11 | HTTP | Unfiltered pages of 25; JSON detail; paste a digest to switch account | Filters and grouping by route; readable headers and body; named accounts; send as another account; action and control as a pair |
| RE-12 | Confined PoC | Code box and job list; no source shown after submission | Agent's source and versions with diff; output live; rerun N times with a success count; run against another version |
| RE-13 | Shell & logs | Operator's own commands, lost on leaving the tab; the agent's are elsewhere | One saved transcript for both actors; search; logs aligned to the step that caused them |
| RE-14 | Code (new) | Source review only, outside the arena | Tree, search and reader; knowledge and hypotheses beside the lines they cite; open a hypothesis from a selection |
| RE-15 | Browser | One stateless visit; DOM as text | Screenshot; console and network log; account session; visit steps |
| RE-16 | Files | Upload and download by typed path | Listing, preview and digest; who created each file; diff against the start state |
| RE-17 | Service forwards | 120-second lease form | Status in the arena header; renew; used by which step. No separate workspace |

RE-11 to RE-14 come first: HTTP, exec and PoC carried almost all recorded actions. RE-15 to RE-17
follow. Named accounts keep secrets server-side, as replay does today.

*Accept, for each tool:* open an agent's operation, change it, run it, link it to a hypothesis and
send the result back, without copying an identifier. Keyboard and 1440-pixel checks pass.

### Phase 5 — Prove it

**RE-18 One real campaign.** Resume an existing campaign through the new path, with operator
approval for the model runs.

| Measure | Baseline | Target |
|---|---|---|
| Notes needed outside the platform to resume | Recorded | None |
| PoC reads per job | Recorded | 2 or fewer |
| Failed `report_finding` calls | Recorded | 10 % or less |
| Findings with an operator verdict | Recorded | All that claim confirmation |
| Steps linked to a hypothesis, outside setup | Not queryable | 95 % or more |
| Refuted hypotheses registered again | Not measured | 0 |

A missed target is reported as missed, and decides what is fixed next.

## Rules for the work

- Each task that touches `api.py` moves its own routes into a module. No separate split project.
- The gateway stays the only door, and enforcement stays in the orchestrator.
- A tool or page that nobody uses in RE-18 is simplified or removed.
- A phase is deployed when accepted, with a database backup and a rehearsed migration.
- No research loop or model run starts without separate operator approval.

## Not now

Benchmark lobby (UX-21), held-out suites (NV-15), exploit reliability matrix (proposed NV-16), fuzzing
(NV-12), VM targets (NV-13), new providers, multi-user accounts (TB-03), automatic hypothesis
generation, embeddings. Search starts with PostgreSQL full text; embeddings need evidence that it
misses things.

What this plan leaves ready for them: pinned targets, linked steps, budgets, verdicts and arena
lifecycle, all independent of the campaign's purpose.

## Risks

- **Migration of live records.** Rehearse on a restored copy; compare counts and digests.
- **The packet hides something important.** It names what it left out, and search reaches it.
- **Wrong knowledge persists.** Unconfirmed label, evidence anchor, staleness, operator correction.
- **Prompt injection through stored notes.** Data labelling, no instructions from entries, and the
  direction channel accepts operators only.
- **Interface sprawl.** One frame for all tools; no tool gets its own layout.

## Decisions

Approved by the operator on 2026-12-22.

1. **The campaign owns the research.** It already exists and holds findings and disclosure; no
   new "project" object.
2. **Expired research arenas are stopped and kept for 7 days.** Disk use is shown, and the period
   can be changed.
3. **Agents may deploy recheck arenas** from the campaign's allowlist, at most two live.
4. **First delivery, in this order:** RE-01, RE-02, RE-03, RE-06, then RE-11 with the part of RE-10
   it needs. It gives the operator a working HTTP tool and a way to steer early.
