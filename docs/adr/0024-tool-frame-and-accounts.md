# ADR-0024: One frame for the arena tools, and named HTTP accounts

- **Status:** Accepted
- **Date:** 2026-12-22
- **Deciders:** research engine lead

## Context

Each tool had its own layout and showed mainly what the operator did there. Taking over
an agent's request meant copying digests between forms. To test access control, the
operator pasted the digest of a request that carried another user's credentials.

## Decision

1. **One frame.** Every tool has a log of all operations by human and agent, a detail
   that is readable first and raw on request, and a form to act. Any operation can be
   linked to a hypothesis, used as evidence, compared, or sent to an agent. The parts
   live in `arena/tool-frame.tsx`; HTTP is the first tool on it.
2. **The chosen hypothesis is shared by the tools** and kept per campaign in the browser
   session. What the operator runs is linked to it. Other actions are linked afterwards
   by an appended event, so the original record does not change.
3. **Named accounts.** An account is the headers that identify one user of the target.
   The operator types them or saves them from a recorded login. They are encrypted at
   rest, never returned, never in an event, and deleted when the arena is destroyed.
4. **Changing account removes the previous one.** The usual credential headers, and
   every header any account of the arena uses, are taken out first. A request that
   would carry two identities is refused.
5. **Only operators send as an account.** An agent can read its own stored requests, so
   it could read the values back.
6. **An operation sent to an agent can be read by that agent,** without the credential
   values, and only while a message about it was delivered to it. It cannot repeat it.
   The message itself carries no text from the target.
7. **Routes are grouped by pattern:** numbers, UUIDs and long tokens become `{id}` when
   the step is recorded, so grouping and filtering use an index.

## Alternatives considered

- **Accounts per campaign.** Sessions belong to one running target; a rebuilt arena has
  other ones.
- **Agents using accounts by name.** Useful, but it needs stored requests without
  credentials first.

## Consequences

- Stored requests hold the credentials they were sent with, as before. The console and
  shared operations withhold them.
- The action boundary (OBS-02) now looks inside included routers. FastAPI keeps an
  included router as one entry, and an action in it would have run without its stop
  gate and budget.
