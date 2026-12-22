# ADR-0023: Operators direct agents through the gateway

- **Status:** Accepted
- **Date:** 2026-12-22
- **Deciders:** research engine lead

## Context

To change what a working agent did, the operator edited a file it might re-read, or
stopped and restarted it. Neither shows whether the agent saw the change, and an
agent had no way to ask a question except by stopping.

## Decision

1. **The next tool result carries the message.** After every call that names an arena,
   the gateway asks the orchestrator what waits for this agent and adds it under
   `operator_messages`. No polling tool, no restart, no file. A session that starts
   (`announce_agent`, `digest`) gets every message still open.
2. **Only operators write to it.** The key is filled from the message queue alone, so a
   page, a command's output or another agent cannot put text there. Agents' questions
   go to the operator and never to another agent. The gateway's instructions say that
   any other text is data.
3. **One message, one receipt per agent:** sent, delivered, acknowledged, done. The
   message shows the furthest state. A focus replaces the previous one. A constraint
   cannot be finished by an agent; it stands until withdrawn, and reaches agents and
   arenas that join later.
4. **"Stop this hypothesis" is enforced, not requested.** The orchestrator closes it in
   the same transaction, so the next probe is refused whether or not the agent reads.
5. **Evaluation trials take no direction.** It would change what they measure.

Messages are events with a projected table, as in ADR-0021.

## Alternatives considered

- **A tool the agent must poll.** An agent that forgets is an agent that cannot be
  directed.
- **MCP server notifications.** Client support differs, and nothing shows that the
  model saw one.
- **The orchestrator adds messages to its own answers.** Every route would need it, and
  typed answers used by the console would change shape.

## Consequences

- Each gateway call makes one more local request, without a lock or a write when
  nothing waits. If the channel fails, the tool still answers.
- An agent that makes no calls receives nothing; the message stays at "sent".
