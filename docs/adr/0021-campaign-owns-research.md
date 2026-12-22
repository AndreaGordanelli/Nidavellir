# ADR-0021: A campaign owns the research of its arenas

- **Status:** Accepted (operator decision, 2026-12-22)
- **Date:** 2026-12-22
- **Deciders:** operator; research engine lead

## Context

Hypotheses, probe budgets, sweeps, the research-mode switch and findings were read
from the events of one arena. An arena lives for hours; research on a product lasts
for weeks. When the arena ended, the next one started with an empty record: agents
registered the same hypotheses again and repeated dead ends. Campaigns (NV-14)
existed, but only as an operator's list of findings.

Two smaller problems have the same cause. State derived by reading recent events
depends on how many are read: bindings came from the newest 256, so a busy arena
could lose its oldest grant. And every probe re-read the arena's whole research
history.

## Decision

The existing campaign owns the research. There is no new project object.

1. **Membership.** An arena belongs to at most one campaign. It joins at launch, by
   reset, by an operator, or when research mode names a lineage; it then stays.
   Membership is a `campaign_arena` event in the campaign's scope. An agent that
   deploys an arena gets the campaign of the grant that let it, and cannot name one.
   Evaluation arenas never join.
2. **Scope.** Research mode, hypotheses, probe budgets, sweeps, shelving and
   deduplication resolve through the campaign. Every decision takes one lock per
   campaign, so probes from two arenas cannot overspend a budget. An arena without a
   campaign behaves as before. The arena's own action allowance and time box stay
   per arena: they bound infrastructure, not research.
3. **Tables are a projection of the events.** `campaigns`, `campaign_arenas`,
   `hypotheses`, `findings` and `agent_bindings` are written only by
   `projection.py`, in the transaction that appends the event. The same handlers can
   rebuild them from the stream. Events stay append-only and remain the evidence.
4. **Import.** After the schema step, `migrate` fills the tables and imports once.
   An arena goes to the campaign of its recorded lineage: the one its newest
   research-mode event names, else the scenario lineage of its findings. An existing
   campaign that already holds those findings or that name is used. Everything else
   is left unassigned and listed. The import only appends events; a second run
   changes nothing.
5. **Ids.** A contract id is unique in a campaign. When two arenas that both used
   `H-1` meet, the older keeps the id and the other is shown as `H-1@<arena>`. From
   its own arena, `H-1` still means its own hypothesis.
6. **Who can read it.** An agent bound to an arena reads the hypotheses of that
   arena's campaign, and gets ids (never titles or verdicts) from deduplication.
   Placing an arena in a campaign is therefore the operator's decision to share the
   campaign's record with the agents bound to that arena, including persistent
   grants that carry over to it. Driving another arena still needs a binding to it.

## Alternatives considered

- **A new project object above campaigns.** One more level for the operator to keep,
  for no behaviour the campaign cannot give.
- **Copy the research into each new arena.** Two records of one hypothesis diverge,
  and budgets would restart.
- **Tables as the record, events as a log.** Would make evidence mutable and leave
  two writers to keep in step.
- **Fill the tables in the Alembic revision.** An adopted, unversioned database is
  stamped at head without running revisions, so it would have been left empty.

## Consequences

- Positive: research survives its arenas; one query reaches a campaign's findings
  and hypotheses; no event window can hide a grant, a pause or a revoke.
- Cost: a change to a handler needs a higher `projection.VERSION`, which makes the
  next `migrate` rebuild. Services must be stopped while it runs, as a deployment
  already does. 20,000 events with 9,600 probes took 11 seconds.
- Cost: an arena cannot leave a campaign. A wrong placement needs a new arena.
- A finding id names its first report. A later event with the same id is ignored.
- `api.py` loses its research and campaign routes to `research_routes.py`; access
  checks move to `access.py`. Later tasks move the routes they touch in the same way.
