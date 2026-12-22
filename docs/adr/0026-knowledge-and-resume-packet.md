# ADR-0026: Campaign knowledge and the resume packet

- **Status:** Accepted
- **Date:** 2026-12-22
- **Deciders:** research engine lead

## Context

Between sessions, what an agent had learned lived in files outside the platform. A new
agent repeated refuted work, and notes about code that had changed looked as good as new.

## Decision

1. **Knowledge entries** are facts, dead ends, decisions and notes of one campaign. They
   cite code as commit, path, lines, symbol and blob hash, and steps by id. The server
   checks every citation, so an entry cannot cite a place that does not exist.
2. **Who said it decides what it is.** An operator's entry is confirmed. An agent's, or an
   imported note's, is a claim until an operator confirms it. Rejected entries stay on
   record, are not handed to agents, and the same text is refused when it comes back.
3. **Stale, not deleted.** Pinning a commit records the blob of every cited path in the pin
   event. An entry whose file differs is stale, and no longer is when the pin moves back.
4. **The resume packet** is built by rule from the rows, without a model, within 6144 bytes:
   direction, changes since this agent's last session, open hypotheses, dead ends and
   facts, findings. Each section has a share, and what is left goes to what prevents wrong
   or repeated work. `left_out` counts the rest and names the call that lists it.
5. **Near the focus** means sharing words with the focus message and its hypothesis; words
   that few entries use weigh more. No embeddings.
6. **The campaign id is enough.** An agent bound as a researcher to a live arena of the
   campaign reads all of its memory. A defender, or an agent whose arenas are gone, does not.
7. **A refuted idea is refused, not only shown.** Registering its `dedup_key` again answers
   409 with the reason, also when the operator had stopped it. `reopens` overrides that
   and is recorded.
8. **Data, never direction.** Direction comes only from operator messages (ADR-0023). Text
   of an entry sits in its own field and every answer says what it is.
9. **The digest** is the packet's arena state in 2 KB, with the focus and campaign id.

## Alternatives considered

- **A summary written by a model.** It can drop or invent a constraint, and nobody can
  tell which rule left something out.
- **Following only the cited lines.** A check often moves elsewhere in the same file. A
  whole file marks too much stale rather than too little.
- **Reading the notes directory from the API.** It would need a mount of private files. A
  script on the host sends the text instead.

## Consequences

- Two empty tables, one index, no replay: the migration takes milliseconds.
- Relevance is lexical. Entries that say the same in other words are found by search, or
  by the counts in `left_out`.
- Imported text is in the append-only events and cannot be removed one entry at a time.
