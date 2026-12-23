"""The code of a campaign's targets, read from pinned checkouts (ADR-0025, RE-04).

The operator puts Git checkouts below ``RESEARCH_SOURCES_DIR``, mounted read-only, and
pins one commit of each to a campaign. Human and agent then search, read, and follow
the history of the same revision, whatever language it is in.

Everything is read from Git's object store by commit, never from the working tree, so
no path or symlink of the target can lead out of the checkout. This module never
clones, fetches, writes or runs anything from it: ``research_code.run_git_bytes``
allows read-only verbs only and disables hooks, helpers and transports.
"""
from __future__ import annotations

import os
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path

from sqlalchemy import select

import projection
import redaction
import research_code
from database import Database, _stringify
from models import CampaignSource, CodeFile, Knowledge, KnowledgeCite
from research_code import ResearchCodeError, run_git_bytes

NOTE = ("Files opened through Nidavellir. An agent may also read source elsewhere, so an "
        "unopened file is not proof that nobody looked at it.")
RULE_PACKS = {"django": ("unscoped-queryset", "bare-auth-view", "bulk-permission",
                         "half-composed-check", "unguarded-verb", "field-validation",
                         "privilege-flags", "template-context", "mutation-order")}
# The checkout source review uses (RESEARCH_REPO_DIR) can be pinned under this name.
REVIEW_CHECKOUT = "research-repo"

MAX_READ_LINES = 400
MAX_TEXT_BYTES = 48 * 1024
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_TREE_BYTES = 64 * 1024 * 1024
MAX_SEARCH_BYTES = research_code.MAX_SEARCH_BYTES
MAX_LINE = 400
PAGE = 50
MAX_ENTRIES = 500

_NAME = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_REGULAR = ("100644", "100755", "100664")


def _root() -> Path | None:
    configured = os.getenv("RESEARCH_SOURCES_DIR")
    return Path(configured).resolve() if configured else None


def _check(path: Path) -> Path:
    """The checkout at ``path``, or why it is refused. Its Git data must be its own:
    a link, a worktree file or an alternates file would read objects from elsewhere."""
    git = path / ".git"
    if path.is_symlink() or not path.is_dir():
        raise ResearchCodeError("it is not a plain directory")
    if not git.exists():
        raise ResearchCodeError("it is not a Git checkout")
    if git.is_symlink() or not git.is_dir():
        raise ResearchCodeError("its .git is a link to another directory; use a full clone")
    objects = git / "objects"
    for folder in (git, objects, objects / "pack", objects / "info", git / "refs"):
        if folder.is_symlink() or (folder.is_dir() and any(
                entry.is_symlink() for entry in os.scandir(folder))):
            raise ResearchCodeError("its .git directory contains links; use a full clone")
    if (objects / "info" / "alternates").exists() or (git / "commondir").exists():
        raise ResearchCodeError("it borrows objects from another repository; use a full clone")
    return path


def _candidates() -> dict[str, Path]:
    found = {}
    review = os.getenv("RESEARCH_REPO_DIR")
    if review and (Path(review) / ".git").exists():
        found[REVIEW_CHECKOUT] = Path(review).resolve()
    root = _root()
    if root is not None and root.is_dir():
        found.update({entry.name: root / entry.name for entry in os.scandir(root)
                      if _NAME.fullmatch(entry.name) and (entry.is_dir() or entry.is_symlink())})
    return found


def checkout(name: str) -> Path:
    path = _candidates().get(name)
    if path is None:
        raise ResearchCodeError(f"no checkout named {str(name)[:64]!r} is provisioned")
    try:
        return _check(path)
    except OSError as exc:
        raise ResearchCodeError("the checkout cannot be read") from exc


def checkouts() -> list[dict]:
    """What the operator can pin, and why something else there cannot be."""
    result = []
    for name in sorted(_candidates()):
        try:
            head = research_code.resolve_ref(checkout(name), "HEAD")
            result.append({"name": name, "head": head, "problem": None})
        except ResearchCodeError as exc:
            result.append({"name": name, "head": None, "problem": str(exc)})
    return result


# --- pins -----------------------------------------------------------------------------


def pin(session, campaign_id: str, *, name: str, checkout_name: str, ref: str,
        rule_pack: str | None, actor: str) -> int:
    """Pin a commit under ``name``. Pinning again under the same name moves it."""
    if not _NAME.fullmatch(name):
        raise ResearchCodeError("a source name is 1-64 letters, digits, dots, dashes or "
                                "underscores")
    if rule_pack is not None and rule_pack not in RULE_PACKS:
        raise ResearchCodeError("unknown rule pack")
    repo = checkout(checkout_name)
    commit = research_code.resolve_ref(repo, ref)
    files = tree(repo, commit)
    return Database._append_event(
        session, projection.CAMPAIGN_SCOPE + campaign_id, actor, projection.SOURCE_EVENT, {
            "campaign_id": campaign_id, "name": name, "checkout": checkout_name,
            "requested_ref": ref, "commit": commit, "files": len(files),
            "rule_pack": rule_pack,
            # RE-05: what tells entries apart that cite a file changed by this move.
            "cited": cited_blobs(session, campaign_id, name, files)}).id


def cited_blobs(session, campaign_id: str, source: str, files: dict[str, str]) -> dict:
    """path -> its blob in ``files``, or None when it is gone, for every path the
    campaign's entries cite in this source. The pin records it (see projection)."""
    paths = session.scalars(select(KnowledgeCite.path).distinct().join(
        Knowledge, Knowledge.id == KnowledgeCite.knowledge_id).where(
        Knowledge.campaign_id == campaign_id, KnowledgeCite.source == source))
    return {path: files.get(path) for path in paths}


def unpin(session, campaign_id: str, name: str, actor: str) -> bool:
    if _pinned(session, campaign_id, name) is None:
        return False
    Database._append_event(session, projection.CAMPAIGN_SCOPE + campaign_id, actor,
                           projection.SOURCE_REMOVED_EVENT, {"name": name})
    return True


def _pinned(session, campaign_id: str, name: str) -> CampaignSource | None:
    return session.scalar(select(CampaignSource).where(
        CampaignSource.campaign_id == campaign_id, CampaignSource.name == name,
        CampaignSource.current == 1))


def pins(campaign_id: str) -> list[CampaignSource]:
    with Database()._session() as session:
        return list(session.scalars(select(CampaignSource).where(
            CampaignSource.campaign_id == campaign_id, CampaignSource.current == 1)
            .order_by(CampaignSource.name)))


def choose(campaign_id: str, name: str | None) -> CampaignSource:
    """The named source, or the only one there is."""
    rows = pins(campaign_id)
    if not rows:
        raise ResearchCodeError("no source is pinned to this campaign; the operator pins one")
    names = ", ".join(row.name for row in rows)
    found = [row for row in rows if row.name == name] if name else rows
    if len(found) != 1:
        raise ResearchCodeError(f"no source named {name[:64]!r}; pinned: {names}" if name else
                                f"several sources are pinned, name one: {names}")
    return found[0]


def revision(row: CampaignSource, ref: str | None) -> tuple[Path, str]:
    repo = checkout(row.checkout)
    return repo, research_code.resolve_ref(repo, ref or row.commit_sha)


# --- the four tools -------------------------------------------------------------------


def _path(path: str | None) -> str:
    """A path inside the tree, without a trailing slash. Empty is the top."""
    path = (path or "").strip().strip("/") if path != "/" else ""
    if len(path) > 1024 or any(ord(char) < 32 for char in path) or path.startswith((":", "~")) \
            or any(part in ("..", ".") for part in path.split("/")):
        raise ResearchCodeError(f"invalid path: {path[:80]!r}")
    return path


def _scope(paths: list[str] | None) -> list[str]:
    if paths and len(paths) > 8:
        raise ResearchCodeError("at most 8 paths per call")
    return [chosen for path in paths or [] if (chosen := _path(path))]


def _clean(raw: bytes) -> str:
    """Source in any encoding: what is not UTF-8 is shown as a replacement mark."""
    return raw.decode("utf-8", "replace")


def _short(text: str, limit: int = MAX_LINE) -> str:
    return text if len(text) <= limit else text[:limit] + " […]"


@lru_cache(maxsize=2)
def tree(repo: Path, commit: str) -> dict[str, str]:
    """path -> blob of every regular file at a commit. Immutable, so it is kept."""
    raw, truncated = run_git_bytes(repo, "ls-tree", "-r", "-z", commit, max_bytes=MAX_TREE_BYTES)
    if truncated:
        raise ResearchCodeError("the revision has too many files to list")
    files = {}
    for entry in raw.split(b"\0"):
        meta, _, name = entry.partition(b"\t")
        mode, _, blob = meta.decode().partition(" ")
        if mode in _REGULAR:
            files[_clean(name)] = blob.removeprefix("blob ")
    return files


def _entry(repo: Path, commit: str, path: str) -> tuple[str, str, str]:
    """(mode, type, object) of one path. Git does not follow links inside a tree."""
    raw, _ = run_git_bytes(repo, "ls-tree", "-z", commit, "--", path)
    for entry in raw.split(b"\0"):
        meta, _, name = entry.partition(b"\t")
        if _clean(name) == path:
            mode, kind, blob = meta.decode().split(" ")
            return mode, kind, blob
    raise ResearchCodeError(f"no {path!r} at {commit[:12]}")


def locate(row: CampaignSource, path: str, ref: str | None = None) -> dict:
    """The version of one regular file at a commit, and its version at the pin."""
    repo, commit = revision(row, ref)
    path = _path(path)
    mode, kind, blob = _entry(repo, commit, path)
    if kind != "blob" or mode not in _REGULAR:
        raise ResearchCodeError(f"{path!r} is not a file")
    return {"path": path, "commit": commit, "blob": blob,
            "blob_at_pin": tree(repo, row.commit_sha).get(path)}


def _listing(repo: Path, commit: str, path: str) -> dict:
    raw, truncated = run_git_bytes(repo, "ls-tree", "-z", f"{commit}:{path}",
                                   max_bytes=MAX_SEARCH_BYTES)
    entries = []
    for entry in raw.split(b"\0")[:-1]:
        meta, _, name = entry.partition(b"\t")
        mode, kind, _ = meta.decode().split(" ")
        entries.append({"name": _clean(name), "kind": "directory" if kind == "tree" else
                        "file" if mode in _REGULAR else "link" if mode == "120000" else
                        "submodule"})
    return {"path": path, "kind": "directory", "entries": entries[:MAX_ENTRIES],
            "total": len(entries), "truncated": truncated or len(entries) > MAX_ENTRIES}


def read(row: CampaignSource, path: str | None, *, start: int = 1, lines: int = 200,
         ref: str | None = None) -> dict:
    """A range of one file, or the entries of a directory."""
    repo, commit = revision(row, ref)
    path = _path(path)
    answer = {"source": row.name, "commit": commit, "pinned": commit == row.commit_sha}
    if not path:
        return {**answer, **_listing(repo, commit, path)}
    mode, kind, blob = _entry(repo, commit, path)
    if kind == "tree":
        return {**answer, **_listing(repo, commit, path)}
    if mode not in _REGULAR:
        raise ResearchCodeError(f"{path!r} is a {'link' if mode == '120000' else 'submodule'}, "
                                "which is not followed")
    raw, truncated = run_git_bytes(repo, "show", f"{commit}:{path}", max_bytes=MAX_FILE_BYTES)
    if b"\0" in raw[:8000]:
        raise ResearchCodeError(f"{path!r} is a binary file")
    # Only line feeds end a line, as in Git and in every editor's numbering.
    whole = _clean(raw).split("\n")
    if whole[-1] == "":
        whole.pop()
    if start > max(1, len(whole)):
        raise ResearchCodeError(f"{path!r} has {len(whole)} lines")
    chosen, size = [], 0
    for line in whole[start - 1:start - 1 + min(lines, MAX_READ_LINES)]:
        line = _short(line.rstrip("\r"), 2000)
        size += len(line.encode()) + 1
        if size > MAX_TEXT_BYTES:
            break
        chosen.append(line)
    end = start - 1 + len(chosen)
    return {**answer, "path": path, "kind": "file", "blob": blob, "start": start, "end": end,
            "total_lines": len(whole), "next_start": end + 1 if end < len(whole) else None,
            # Above the size limit the count is a lower bound, and the rest is not readable.
            "truncated": truncated, "text": "\n".join(chosen)}


def _grep_lines(raw: bytes) -> list[tuple[bytes, bytes, bytes]]:
    """(name, line number, text) of each match in ``git grep -n -z`` output. A name may
    contain a line feed, so a match is read field by field. One cut short is dropped."""
    found, start = [], 0
    while (name := raw.find(b"\0", start)) >= 0:
        number = raw.find(b"\0", name + 1)
        end = raw.find(b"\n", number + 1) if number >= 0 else -1
        if end < 0:
            break
        found.append((raw[start:name], raw[name + 1:number], raw[number + 1:end]))
        start = end + 1
    return found


def search(row: CampaignSource, query: str, *, regex: bool = False, ignore_case: bool = False,
           paths: list[str] | None = None, offset: int = 0, ref: str | None = None) -> dict:
    """Lines containing ``query``, as text unless ``regex`` (POSIX extended)."""
    repo, commit = revision(row, ref)
    if not query.strip() or any(char in query for char in "\n\r\0"):
        raise ResearchCodeError("search for one line of text")
    raw, truncated = run_git_bytes(
        repo, "grep", "-n", "-z", "-I", "--no-color", "-E" if regex else "-F",
        *(["-i"] if ignore_case else []), "-e", query, commit, "--", *_scope(paths),
        ok_codes=(0, 1), max_bytes=MAX_SEARCH_BYTES)
    found = _grep_lines(raw)
    matches = []
    for name, number, text in found[offset:offset + PAGE]:
        matches.append({"path": _clean(name).partition(":")[2], "line": int(number),
                        "text": _short(_clean(text).strip())})
    after = offset + len(matches)
    return {"source": row.name, "commit": commit, "pinned": commit == row.commit_sha,
            "query": query, "matches": matches, "total": len(found),
            "total_complete": not truncated, "next_offset": after if after < len(found) else None}


def rules(row: CampaignSource, rule: str, *, paths: list[str] | None = None,
          offset: int = 0) -> dict:
    """Candidates of one rule of the source's pack. No status proves that a flaw exists
    or is absent."""
    pack = RULE_PACKS.get(row.rule_pack or "", ())
    if rule not in pack:
        raise ResearchCodeError(f"rules of this source: {', '.join(pack)}" if pack else
                                "this source has no rule pack; search it as text")
    found = research_code.sibling_search(checkout(row.checkout), row.commit_sha, rule,
                                         _scope(paths) or ["*.py"], offset=offset)
    data = found["data"]
    return {"source": row.name, "commit": row.commit_sha, "pinned": True, "query": f"rule:{rule}",
            "matches": [{"path": site["file"], "line": site["line"], "text": site["evidence"],
                         "status": site["status"], "classification": site["classification"]}
                        for site in data["sites"]],
            "total": data["total_matches"], "total_complete": data["total_matches_complete"],
            "next_offset": data["next_offset"], "note": data["pattern_status"],
            "limits": found["truncation"]["note"] or None}


def history(row: CampaignSource, path: str | None = None, *, offset: int = 0,
            ref: str | None = None) -> dict:
    """Commits that changed a file or directory, newest first, back from the revision."""
    repo, commit = revision(row, ref)
    path = _path(path)
    raw, _ = run_git_bytes(repo, "log", f"--skip={offset}", f"--max-count={PAGE + 1}", "-z",
                           "--format=%H%x1f%an%x1f%cI%x1f%s", commit, "--",
                           *([path] if path else []), max_bytes=MAX_SEARCH_BYTES)
    commits = []
    for entry in raw.split(b"\0"):
        parts = _clean(entry).split("\x1f", 3)
        if len(parts) == 4:
            commits.append(dict(zip(("commit", "author", "at", "subject"),
                                    (*parts[:3], _short(parts[3])), strict=True)))
    return {"source": row.name, "commit": commit, "pinned": commit == row.commit_sha,
            "path": path, "commits": commits[:PAGE],
            "next_offset": offset + PAGE if len(commits) > PAGE else None}


def compare(row: CampaignSource, from_ref: str, *, to_ref: str | None = None,
            path: str | None = None, offset: int = 0) -> dict:
    """What changed between two revisions: the files, or the patch of one file."""
    repo, new = revision(row, to_ref)
    old = research_code.resolve_ref(repo, from_ref)
    path = _path(path)
    answer = {"source": row.name, "from_commit": old, "to_commit": new, "path": path}
    if path and any(_is_file(repo, commit, path) for commit in (old, new)):
        raw, truncated = run_git_bytes(repo, "diff", "--no-color", "--no-renames", old, new,
                                       "--", path, max_bytes=MAX_SEARCH_BYTES)
        whole = _clean(raw).split("\n")[:-1]
        shown = [_short(line, 2000) for line in whole[offset:offset + MAX_READ_LINES]]
        while len("\n".join(shown).encode()) > MAX_TEXT_BYTES:
            shown.pop()
        after = offset + len(shown)
        return {**answer, "patch": "\n".join(shown), "total_lines": len(whole),
                "next_offset": after if after < len(whole) else None, "truncated": truncated}
    scope = ("--no-renames", "-z", old, new, "--", *([path] if path else []))
    states, cut = run_git_bytes(repo, "diff", "--name-status", *scope, max_bytes=MAX_SEARCH_BYTES)
    counts, cut_too = run_git_bytes(repo, "diff", "--numstat", *scope, max_bytes=MAX_SEARCH_BYTES)
    changed = {}
    for entry in counts.split(b"\0")[:-1]:
        added, removed, name = _clean(entry).split("\t", 2)
        changed[name] = [None if value == "-" else int(value) for value in (added, removed)]
    words = {"A": "added", "D": "removed"}
    fields = [_clean(field) for field in states.split(b"\0")[:-1]]
    files = [{"path": name, "change": words.get(state, "changed"),
              "added": changed.get(name, [None, None])[0],
              "removed": changed.get(name, [None, None])[1]}
             for state, name in zip(fields[::2], fields[1::2], strict=False)]
    page = files[offset:offset + 200]
    return {**answer, "files": page, "total": len(files),
            "next_offset": offset + 200 if offset + 200 < len(files) else None,
            "truncated": cut or cut_too}


def _is_file(repo: Path, commit: str, path: str) -> bool:
    try:
        return _entry(repo, commit, path)[1] == "blob"
    except ResearchCodeError:
        return False


# --- what was looked at ---------------------------------------------------------------


def record(session, lab_id: str, campaign_id: str, actor: str, op: str, answer: dict,
           hypothesis_id: str | None) -> None:
    """One step per lookup (ADR-0022); reading a file also marks it on the map."""
    kept = {key: answer[key] for key in ("source", "commit", "from_commit", "to_commit", "path",
                                         "kind", "blob", "start", "end", "total_lines", "total")
            if key in answer}
    if "query" in answer:
        kept["query"] = redaction.redact(answer["query"])[:300]
    if hypothesis_id is not None:
        kept["hypothesis_id"] = hypothesis_id
    Database._append_event(session, lab_id, actor, projection.CODE_EVENT,
                           {"op": op, "campaign_id": campaign_id, **kept})


def _areas(files: dict[str, str], seen: dict[str, CodeFile], under: str, limit: int) -> list[dict]:
    """Directories with their counts. The largest is split until there are ``limit``, so
    deep trees show parts of similar size instead of one ``src``."""
    def split(prefix: str) -> dict[str, list[str]]:
        parts: dict[str, list[str]] = {}
        for name in groups[prefix]:
            head, slash, _ = name[len(prefix):].partition("/")
            parts.setdefault(prefix + head + "/" if slash else prefix, []).append(name)
        return parts

    groups = {under: [name for name in files if name.startswith(under)]}
    whole: set[str] = set()  # areas that hold only their own files
    while len(groups) < limit:
        open_ = [area for area in groups if area not in whole]
        if not open_:
            break
        largest = max(open_, key=lambda area: (len(groups[area]), area))
        parts = split(largest)
        if len(groups) - 1 + len(parts) > limit and len(groups) > 1:
            break
        del groups[largest]
        if largest in parts:
            whole.add(largest)
        groups.update(parts)
    result = []
    for area, names in groups.items():
        opened = [seen[name] for name in names if name in seen]
        result.append({
            "area": area or "./", "only_own_files": area in whole, "files": len(names),
            "opened": len(opened),
            "changed_since": sum(item.blob != files[item.path] for item in opened),
            "last_opened_at": _stringify(max((item.last_at for item in opened), default=None))})
    return sorted(result, key=lambda item: item["area"])


def code_map(campaign_id: str, *, name: str | None = None, under: str | None = None,
             limit: int = 14) -> dict:
    """Per source: how much was opened, by area, and what changed since."""
    rows = [choose(campaign_id, name)] if name else pins(campaign_id)
    prefix = _path(under)
    with Database()._session() as session:
        seen: dict[str, dict[str, CodeFile]] = {}
        for item in session.scalars(select(CodeFile).where(CodeFile.campaign_id == campaign_id)):
            seen.setdefault(item.source, {})[item.path] = item
    result = []
    for row in rows:
        opened = seen.get(row.name, {})
        entry = source_view(row)
        try:
            files = tree(checkout(row.checkout), row.commit_sha)
        except ResearchCodeError as exc:
            result.append({**entry, "opened": len(opened), "problem": str(exc), "areas": []})
            continue
        here = [item for path, item in opened.items() if path in files]
        result.append({
            **entry, "problem": None, "opened": len(here),
            "changed_since": sum(item.blob != files[item.path] for item in here),
            "gone": len(opened) - len(here),
            "readers": dict(Counter(kind for item in here for kind in (
                ("agent",) * item.by_agent + ("human",) * item.by_human))),
            "areas": _areas(files, opened, prefix + "/" if prefix else "", limit)})
    return {"campaign_id": campaign_id, "note": NOTE, "sources": result}


def source_view(row: CampaignSource) -> dict:
    return {"name": row.name, "checkout": row.checkout, "commit": row.commit_sha,
            "requested_ref": row.requested_ref, "files": row.files, "rule_pack": row.rule_pack,
            "rules": list(RULE_PACKS.get(row.rule_pack or "", ())),
            "pinned_by": row.pinned_by, "pinned_at": _stringify(row.pinned_at)}
