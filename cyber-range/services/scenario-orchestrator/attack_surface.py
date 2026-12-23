"""What of a campaign's target was tested, and what nobody has touched.

Two records are compared: the routes that the pinned source declares, and the routes
that were requested through Nidavellir. The source is read as text, one line at a time
(``ROUTES``), so a route built at run time or written over several lines is not seen,
and one that is seen may not be reachable.

A declaration rarely shows the prefix its router is mounted under, so a request also
counts for a route its path ends with. Where that fits several declarations equally well
they are ``unclear``: neither claimed as tested nor as untouched.
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from sqlalchemy import select

import code_workspace
import research_code
import research_steps
from database import Database
from models import CodeFile, ResearchStep
from projection import route_of
from research_code import ResearchCodeError, run_git_bytes

NOTE = ("Routes are read from the source as text. One that is built at run time or written over "
        "several lines is missing here, and requests sent outside Nidavellir are not seen.")
STATES = ("untouched", "requested", "tested", "unclear", "undeclared")
MAX_ROUTES = 2000  # of each kind

_VERBS = "get|post|put|patch|delete|head|options"
_ROUTER = r"\b(?:app|router|routes|server|fastify|\w+Router|\w+_router)"
# (file suffixes, POSIX pattern for git grep, the line's method and path, only these files)
ROUTES = (
    # Flask, FastAPI, Starlette, Sanic
    ((".py",), rf"@[A-Za-z_][A-Za-z0-9_.]*\.({_VERBS}|route|api_route|websocket)\(",
     re.compile(rf"@\w[\w.]*\.(?P<verb>{_VERBS}|route|api_route|websocket)\(\s*"
                r"(?:path\s*=\s*|rule\s*=\s*)?r?[\"'](?P<path>[^\"']*)[\"'](?P<rest>.*)"), None),
    # Django
    ((".py",), r"path\(.*,", re.compile(r"\bpath\(\s*r?[\"'](?P<path>[^\"']*)[\"']\s*,(?!\s*include)"),
     re.compile(r"(^|/)urls(_\w+)?\.py$|(^|/)urls/")),
    # Express, Koa, Fastify
    ((".js", ".cjs", ".mjs", ".ts"), rf"\.({_VERBS}|all)\([[:space:]]*[\"'`]/",
     re.compile(rf"{_ROUTER}\.(?P<verb>{_VERBS}|all)\(\s*[\"'`](?P<path>/[^\"'`]*)[\"'`]"), None),
    # Go: net/http, Gin, Echo, chi
    ((".go",), r"\.(GET|POST|PUT|PATCH|DELETE|Any|Get|Post|Put|Patch|Delete|Handle|HandleFunc)\(\"",
     re.compile(r"\.(?P<verb>GET|POST|PUT|PATCH|DELETE|Any|Get|Post|Put|Patch|Delete|Handle"
                r"|HandleFunc)\(\"(?:(?P<named>[A-Z]+) )?(?P<path>/[^\"]*)\"\s*,"), None),
    # Spring
    ((".java", ".kt"), r"@(Get|Post|Put|Patch|Delete|Request)Mapping\(",
     re.compile(r"@(?P<verb>Get|Post|Put|Patch|Delete|Request)Mapping\((?:.*?\b(?:value|path)\s*=\s*)?"
                r"\s*[\[{]?\s*\"(?P<path>[^\"]*)\"(?P<rest>.*)"), None),
    # Laravel
    ((".php",), r"Route::(get|post|put|patch|delete|options|any)\(",
     re.compile(r"Route::(?P<verb>get|post|put|patch|delete|options|any)\(\s*"
                r"[\"'](?P<path>[^\"']*)[\"']"), None),
    # ASP.NET
    ((".cs",), r"(\[Http|\.Map)(Get|Post|Put|Patch|Delete)\(",
     re.compile(r"(?:\[Http|\.Map)(?P<verb>Get|Post|Put|Patch|Delete)\(\"(?P<path>[^\"]*)\""), None),
    # Rails, Sinatra
    ((".rb",), r"^[[:space:]]*(get|post|put|patch|delete)[[:space:]]+[\"']",
     re.compile(r"^\s*(?P<verb>get|post|put|patch|delete)\s+[\"'](?P<path>[^\"']*)[\"']"),
     re.compile(r"(^|/)(routes\.rb|routes/.*|app\.rb|.*_app\.rb)$")),
)
# Tests and dependencies call routes or declare someone else's.
_ELSEWHERE = re.compile(r"(^|/)(tests?|specs?|__tests__|node_modules|vendor|third_party|examples?"
                        r"|docs?)/|(^|/)test_[^/]*$|(_test|\.test|\.spec|Test|Tests)\.\w+$")
_METHODS = re.compile(r"\bmethods?\s*=\s*[\[({]*(?P<list>[^\])}]*)")
_NAMED = re.compile(rf"\b({_VERBS})\b", re.IGNORECASE)
# One segment that stands for any value, and one that takes the rest of the path.
_PLACEHOLDER = re.compile(r"[{<].*[}>]|^:|^\*$|\$\{")
_REST = re.compile(r"^\*|\*\*|:path\}|^<path:|\.\.\.\}")


@dataclass(frozen=True)
class Declared:
    path: str  # of the file
    line: int
    route: str
    methods: tuple[str, ...]  # empty: any

    @property
    def segments(self) -> tuple[str, ...]:
        return _segments(self.route)


def _segments(route: str) -> tuple[str, ...]:
    return tuple(part for part in route.split("/") if part)


def _methods(match: re.Match) -> tuple[str, ...]:
    found = match.groupdict()
    verb, rest = (found.get("verb") or "").lower(), found.get("rest") or ""
    if verb in _VERBS.split("|"):
        return (verb.upper(),)
    if found.get("named"):
        return (found["named"],)
    if listed := _METHODS.search(rest):
        return tuple(sorted({name.upper() for name in _NAMED.findall(listed["list"])}))
    return ("GET",) if verb in ("route", "websocket") else ()


@lru_cache(maxsize=8)
def declared(repo: Path, commit: str) -> tuple[tuple[Declared, ...], bool]:
    """The routes the source declares at a commit, and whether that is all of them. A
    commit does not change, so the answer is kept."""
    names = code_workspace.tree(repo, commit)
    found: dict[tuple, Declared] = {}
    complete = True
    for suffixes, pattern, line_of, only in ROUTES:
        if not any(name.endswith(suffixes) for name in names):
            continue
        raw, truncated = run_git_bytes(
            repo, "grep", "-n", "-z", "-I", "--no-color", "-E", "-e", pattern, commit, "--",
            *(f"*{suffix}" for suffix in suffixes), ok_codes=(0, 1),
            max_bytes=research_code.MAX_SEARCH_BYTES)
        complete = complete and not truncated
        for name, number, text in code_workspace._grep_lines(raw):
            file = code_workspace._clean(name).partition(":")[2]
            if _ELSEWHERE.search(file) or (only and not only.search(file)):
                continue
            match = line_of.search(code_workspace._clean(text)[:code_workspace.MAX_LINE])
            # Spring puts the prefix of a whole class in the same annotation, without a method.
            if match and not (match.groupdict().get("verb") == "Request"
                              and not _METHODS.search(match["rest"])):
                route = "/" + match["path"].split("?", 1)[0].strip("/")
                found[file, int(number)] = Declared(file, int(number), route, _methods(match))
    rows = sorted(found.values(), key=lambda row: (row.route, row.path, row.line))
    return tuple(rows[:MAX_ROUTES]), complete and len(rows) <= MAX_ROUTES


def _fit(row: Declared, method: str | None, wanted: tuple[str, ...]) -> tuple | None:
    """How well a declaration explains a request, larger being better, or None."""
    if row.methods and method not in row.methods and not (method == "HEAD" and "GET" in row.methods):
        return None
    segments = row.segments
    literal = sum(not _PLACEHOLDER.search(part) for part in segments)
    if segments and _REST.search(segments[-1]):
        # The rest of the path can be of any length, so only the start is compared.
        head = segments[:-1]
        starts = range(len(wanted) - len(head)) if literal else (0,)
        ways = [start for start in starts if len(wanted) > start + len(head)
                and _same(head, wanted[start:start + len(head)])]
        return (literal, 0, ways[0] == 0) if ways else None
    start = len(wanted) - len(segments)
    # Without a word of its own a route would explain the end of every path.
    if start < 0 or (start and not literal) or not _same(segments, wanted[start:]):
        return None
    return literal, len(segments), start == 0


def _same(segments: tuple[str, ...], wanted: tuple[str, ...]) -> bool:
    return all(_PLACEHOLDER.search(part) or route_of(part) == other
               for part, other in zip(segments, wanted, strict=True))


def _credit(rows: tuple[Declared, ...], requested: list[dict]) -> tuple[dict, dict, set[int]]:
    """Per declaration the requests it explains, those it may explain, and which requests
    any explains."""
    sure, maybe, explained = defaultdict(list), defaultdict(list), set()
    # Only a declaration that shares a segment, or has a placeholder only, can fit.
    by_word: dict[str, set[int]] = defaultdict(set)
    for index, row in enumerate(rows):
        words = [route_of(part) for part in row.segments if not _PLACEHOLDER.search(part)]
        by_word[words[-1] if words else ""].add(index)
    for number, item in enumerate(requested):
        wanted = _segments((item["route"] or "/").split("?", 1)[0])
        candidates = set().union(*(by_word.get(word, set()) for word in {"", *wanted}))
        fits = {index: fit for index in candidates
                if (fit := _fit(rows[index], item["method"], wanted)) is not None}
        if not fits:
            continue
        explained.add(number)
        best = max(fits.values())
        chosen = [index for index, fit in fits.items() if fit == best]
        for index in chosen:
            (sure if len(chosen) == 1 else maybe)[index].append(item)
    return sure, maybe, explained


def _view(items: list[dict], arenas: dict[int, str]) -> dict:
    newest = max(items, key=lambda item: item["newest_step"], default=None)
    answers: dict[str, int] = {}
    for item in items:
        for name, count in item["answers"].items():
            answers[name] = answers.get(name, 0) + count
    return {"requests": sum(item["requests"] for item in items),
            "linked": any(item["hypotheses"] for item in items), "answers": answers,
            "last_at": newest and newest["last_at"],
            "arena_id": newest and arenas.get(newest["newest_step"]),
            "requested_as": sorted({f"{item['method']} {item['route']}" for item in items})[:10]}


def surface(campaign_id: str) -> dict:
    """Every route that is declared or was requested, with what was done to it."""
    page = research_steps.routes({"campaign_id": campaign_id}, limit=MAX_ROUTES)
    # A request that got no answer reached nothing.
    requested = [item for item in page["routes"]
                 if item["requests"] > item["answers"]["failed"]]
    with Database()._session() as session:
        arenas = dict(session.execute(select(ResearchStep.id, ResearchStep.arena_id).where(
            ResearchStep.id.in_([item["newest_step"] for item in requested]))).all())
        opened = {(item.source, item.path) for item in session.scalars(
            select(CodeFile).where(CodeFile.campaign_id == campaign_id))}
    routes, sources, explained = [], [], set()
    for pin in code_workspace.pins(campaign_id):
        source = {"name": pin.name, "commit": pin.commit_sha, "problem": None, "declared": 0,
                  "complete": True, "files": pin.files, "opened": 0}
        sources.append(source)
        try:
            repo = code_workspace.checkout(pin.checkout)
            names = code_workspace.tree(repo, pin.commit_sha)
            rows, source["complete"] = declared(repo, pin.commit_sha)
        except ResearchCodeError as exc:
            source["problem"] = str(exc)
            continue
        source["declared"] = len(rows)
        source["opened"] = sum((pin.name, name) in opened for name in names)
        sure, maybe, known = _credit(rows, requested)
        explained |= known
        for index, row in enumerate(rows):
            view = _view(sure.get(index) or maybe.get(index, []), arenas)
            state = ("tested" if view["linked"] else "requested") if index in sure else (
                "unclear" if index in maybe else "untouched")
            routes.append({"state": state, "methods": list(row.methods), "route": row.route,
                           "source": pin.name, "path": row.path, "line": row.line,
                           "file_opened": (pin.name, row.path) in opened, **view})
    for number, item in enumerate(requested):
        if number not in explained:
            routes.append({"state": "undeclared", "methods": [item["method"]],
                           "route": item["route"], "source": None, "path": None, "line": None,
                           "file_opened": None, **_view([item], arenas)})
    return {"campaign_id": campaign_id, "note": NOTE, "sources": sources,
            "counts": {state: sum(row["state"] == state for row in routes) for state in STATES},
            "requested_complete": page["total"] <= MAX_ROUTES, "routes": routes}
