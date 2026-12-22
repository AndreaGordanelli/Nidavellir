# ADR-0025: A read-only code workspace on pinned commits

- **Status:** Accepted
- **Date:** 2026-12-22
- **Deciders:** research engine lead

## Context

The code tools were for operators only, read one configured checkout, and recognised
Django and Paperless patterns. On a Java or a Go target they gave nothing. Which parts
of a codebase had been read was not recorded anywhere.

## Decision

1. **A campaign pins commits.** The operator puts full Git clones below one directory,
   mounted read-only into the API, and pins a commit of one under a name. The same
   name again moves the pin; older pins stay on record. Several can be pinned, also of
   one checkout, to compare versions.
2. **Read from Git's object store, never from the working tree.** Every lookup names a
   commit. Links and submodules are reported, not followed. The only Git verbs are the
   read-only ones of `research_code`, without hooks, helpers, transports or a search
   for a repository above the directory. A checkout is refused when it is a link, a
   worktree, or borrows objects, because those read data from elsewhere.
3. **Four tools without language rules:** search, read a range, history, compare. Human
   and agent call the same functions. The Django classifiers are a rule pack that a
   pin can name.
4. **The pin is the grant.** Agents reach the source through an arena they are bound to
   as a researcher, and only that campaign's. Pinning says so in the console.
5. **A lookup is a step** (ADR-0022) and can name its hypothesis. It costs no probe and
   no arena action: it does not touch the target.
6. **The map of opened files** keeps, per file, the version, the lines and whether a
   human or an agent opened it. A file whose content differs at the current pin counts
   as changed since. The map always says that source can also be read elsewhere.

## Alternatives considered

- **Reading the working tree.** Links in the target could lead out of it, and an
  operator's edit would change what a citation means.
- **Cloning from the service.** Needs egress and credentials in the API.
- **A language index (symbols, call graph).** One per language to keep; text search
  answers the same question on all of them. It can be added as a rule pack.

## Consequences

- Two empty tables and no replay: the migration takes milliseconds.
- Every opened file adds one event.
- Git runs in the API process's container, with a 30 s limit and bounded output. The
  file lists of the two revisions used last are kept in memory, about 200 bytes a file.
- A lookup by path finds a file that moved as a new one.
