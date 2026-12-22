# ADR-0022: Every action is a step linked to its hypothesis

- **Status:** Accepted
- **Date:** 2026-12-22
- **Deciders:** research engine lead

## Context

An action checked its hypothesis, charged the budget and then forgot it: the event
that recorded the action did not name the hypothesis. The link existed only inside
truncated call previews. The HTTP ledger read every manifest from disk for each page,
and stored one record for identical requests, so who sent what and why was lost.

## Decision

1. **One table, `research_steps`.** One row per HTTP request, command, page visit, PoC
   job and file transfer: actor, campaign, arena, hypothesis, target, result, time and
   the digest or job it produced. It is a projection of the events (ADR-0021), keyed by
   the event that recorded the action. Bodies stay in the content store.
2. **The event names the hypothesis.** An action that reached no answer is recorded too
   (`action_failed`), because it spent a probe. A citation that names no known
   hypothesis is refused for operators as it already was for agents.
3. **The ledger lists what was sent.** A request sent twice is two rows with one digest.
   Listing reads the table; opening one still verifies the stored bytes.
4. **A finding has one hypothesis:** the one its report names, else the only one its
   cited requests tested, else the one later closed with that finding. What it cites is
   in `finding_evidence`.
5. **Older steps** are linked once, by appended events. The call's own record states the
   hypothesis; failing that, the order of budget charges does when all outstanding ones
   name the same hypothesis. Otherwise the step says that no record names it. Stored
   transactions that no event mentions are added to the ledger with their own time.

## Alternatives considered

- **Columns on spans.** Spans are telemetry: they can be dropped, sampled and pruned.
- **A table for HTTP only.** Every other tool would then need its own link and filters.
- **Guessing by time.** A wrong link in evidence is worse than a missing one.

## Consequences

- The events of new actions carry one more field; readers ignore it.
- `migrate` reads the whole content store once, with services stopped.
