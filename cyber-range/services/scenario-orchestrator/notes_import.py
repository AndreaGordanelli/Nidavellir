"""Existing Markdown notes become knowledge entries (ADR-0026, RE-05).

One entry per section that has text of its own, titled with its headings. Splitting is by
rule and nothing in a note is interpreted or followed: every entry arrives unconfirmed,
with the file and heading it came from.
"""
from __future__ import annotations

import re
from functools import lru_cache

import code_workspace
import knowledge
from models import CampaignSource
from research_code import ResearchCodeError

MAX_FILES = 50  # in one request
MAX_FILE = 1024 * 1024
MAX_SECTIONS = 2000

_HEADING = re.compile(r" {0,3}(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*\Z")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
# A whole section can be filed as a dead end by its heading, and only by that.
_DEAD_END = re.compile(r"(?:dead[ -]ends?|refuted|ruled out|negative results?)\b", re.IGNORECASE)
_PLACE = re.compile(r"(?<![\w/.-])((?:[\w.@+-]+/)*[\w.@+-]+\.[A-Za-z][\w]{0,9})"
                    r"(?:(?::|#L)(\d{1,7})(?:-L?(\d{1,7}))?)?(?![\w/])")


def sections(text: str) -> list[dict]:
    """``[{headings, body, line}]``: each heading with the text up to the next one."""
    found, headings, body, fence = [], [], [], None
    start = 1

    def close():
        content = "\n".join(body).strip("\n")
        if content.strip():
            found.append({"headings": [title for _, title in headings], "body": content,
                          "line": start})

    lines = text.replace("\r\n", "\n").split("\n")
    skip = 0
    if lines[0].strip() == "---":  # front matter stays part of nothing
        skip = next((n + 1 for n, line in enumerate(lines[1:], 1) if line.strip() == "---"), 0)
    start = skip + 1
    for number, line in enumerate(lines[skip:], skip + 1):
        marker = _FENCE.match(line)
        if fence:
            if marker and line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                fence = None
        elif marker:
            fence = marker.group(1)
        heading = None if fence or marker else _HEADING.fullmatch(line)
        if heading is None:
            body.append(line)
            continue
        close()
        level, body, start = len(heading.group(1)), [], number
        headings = [item for item in headings if item[0] < level] + [(level, heading.group(2))]
    close()
    return found


def _parts(body: str) -> list[str]:
    """A section longer than an entry may be is split at blank lines, never cut."""
    parts, current = [], ""
    for block in re.split(r"\n\s*\n", body):
        pieces = [block[i:i + knowledge.MAX_BODY]
                  for i in range(0, len(block), knowledge.MAX_BODY)] or [""]
        for piece in pieces:
            if current and len(current) + 2 + len(piece) > knowledge.MAX_BODY:
                parts.append(current)
                current = ""
            current = f"{current}\n\n{piece}" if current else piece
    return [*parts, current] if current.strip() else parts


def places(text: str, by_name: dict[str, list[str]]) -> list[dict]:
    """The files a note names, where a name fits exactly one file of the revision."""
    if not by_name:
        return []
    found: dict[tuple, dict] = {}
    for path, start, end in _PLACE.findall(text):
        hits = [name for name in by_name.get(path.rpartition("/")[2], ())
                if name == path or name.endswith("/" + path)]
        hits = [path] if path in hits else hits
        if len(hits) == 1:
            found.setdefault((hits[0], start), {
                "path": hits[0], "start": int(start) if start else None,
                "end": int(end) if end else None})
    return list(found.values())[:knowledge.MAX_CITES]


def run(session, campaign_id: str, files: list[dict], *, actor: str,
        source: CampaignSource | None, ref: str | None, dry_run: bool) -> dict:
    """Import ``[{name, text}]``. The same section imported again adds nothing."""
    by_name: dict[str, list[str]] = {}
    if source is not None:
        repo, commit = code_workspace.revision(source, ref)
        then = code_workspace.tree(repo, commit)
        pinned = code_workspace.tree(repo, source.commit_sha)
        for path in then:
            by_name.setdefault(path.rpartition("/")[2], []).append(path)

    @lru_cache(maxsize=None)
    def length(path: str) -> int:
        try:
            return code_workspace.read(source, path, lines=1, ref=commit)["total_lines"]
        except ResearchCodeError:
            return 0

    def cite(place: dict) -> dict:
        path, start = place["path"], place["start"]
        end = max(place["end"] or 0, start or 0) or None
        if start is not None and not 1 <= start <= end <= length(path):
            start = end = None  # lines the file does not have: it is still about the file
        return {"source": source.name, "path": path, "commit": commit, "blob": then[path],
                "start": start, "end": end, "symbol": None,
                "stale": pinned.get(path) != then[path]}

    report, total = [], 0
    for item in files:
        counts = {"file": item["name"], "entries": 0, "new": 0, "already_there": 0,
                  "dead_ends": 0, "cited_places": 0, "skipped": []}
        for section in sections(item["text"]):
            headings = section["headings"]
            title = " / ".join(headings)[-knowledge.MAX_TITLE:] or item["name"]
            kind = "dead_end" if any(_DEAD_END.match(name) for name in headings) else "note"
            parts = _parts(section["body"])
            for number, body in enumerate(parts, 1):
                total += 1
                if total > MAX_SECTIONS:
                    raise knowledge.KnowledgeRefused(
                        "too_many_sections", f"more than {MAX_SECTIONS} sections in one request; "
                        "send fewer files at once", 413)
                named = f"{title} ({number}/{len(parts)})" if len(parts) > 1 else title
                cites = [cite(place) for place in places(body, by_name)]
                counts["entries"] += 1
                counts["dead_ends"] += kind == "dead_end"
                counts["cited_places"] += len(cites)
                try:
                    _, created = knowledge.remember(
                        session, campaign_id, author=actor, author_kind="import", kind=kind,
                        title=named[:knowledge.MAX_TITLE], body=body, cites=cites,
                        source_file=item["name"],
                        source_heading=f"line {section['line']}: {title}"[:300])
                    counts["new" if created else "already_there"] += 1
                except knowledge.KnowledgeRefused as exc:  # an operator rejected it before
                    counts["skipped"].append({"line": section["line"], "why": str(exc)})
        report.append(counts)
    if dry_run:
        session.rollback()
    return {"campaign_id": campaign_id, "dry_run": dry_run, "files": report,
            "entries": sum(item["entries"] for item in report),
            "new": sum(item["new"] for item in report)}
