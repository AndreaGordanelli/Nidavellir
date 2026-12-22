#!/usr/bin/env python3
"""Import Markdown notes into a campaign as unconfirmed knowledge (RE-05).

Reads *.md below a directory and sends them to the orchestrator; it changes no note and
prints file names and counts, never their text. Standard library only.

  NIDAVELLIR_API_KEY=... scripts/import-notes.py NOTES_DIR --campaign ID            # dry run
  NIDAVELLIR_API_KEY=... scripts/import-notes.py NOTES_DIR --campaign ID --write

With --source and --ref, files that the notes name are cited at that revision, so entries
turn stale when the code moves on. Running it again adds only what is new.
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BATCH_FILES = 50
BATCH_BYTES = 2 * 1024 * 1024
MAX_FILE = 1024 * 1024


def notes(root: Path, exclude: list[str]):
    """(relative name, text, problem) of every note. Links are not followed."""
    for folder, folders, names in os.walk(root, followlinks=False):
        folders[:] = sorted(name for name in folders if not name.startswith("."))
        for name in sorted(names):
            path = Path(folder, name)
            relative = path.relative_to(root).as_posix()
            if path.suffix.lower() not in (".md", ".markdown") or any(
                    Path(relative).match(pattern) for pattern in exclude):
                continue
            if path.is_symlink():
                yield relative, None, "a link"
            elif path.stat().st_size > MAX_FILE:
                yield relative, None, "larger than 1 MiB"
            else:
                try:
                    yield relative, path.read_text(encoding="utf-8"), None
                except UnicodeDecodeError:
                    yield relative, None, "not UTF-8"


def batches(files: list[dict]):
    batch, size = [], 0
    for item in files:
        length = len(item["text"].encode())
        if batch and (len(batch) == BATCH_FILES or size + length > BATCH_BYTES):
            yield batch
            batch, size = [], 0
        batch.append(item)
        size += length
    if batch:
        yield batch


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("directory", type=Path)
    parser.add_argument("--campaign", required=True)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--source", help="name of a pinned source the notes are about")
    parser.add_argument("--ref", help="commit or tag the notes were written on")
    parser.add_argument("--exclude", action="append", default=[], help="glob, may be repeated")
    parser.add_argument("--write", action="store_true", help="record; without it nothing is kept")
    args = parser.parse_args()
    key = os.environ.get("NIDAVELLIR_API_KEY")
    if not key:
        parser.error("set NIDAVELLIR_API_KEY to an operator key")
    if args.ref and not args.source:
        parser.error("--ref needs --source")
    if not args.directory.is_dir():
        parser.error("not a directory")
    found = list(notes(args.directory, args.exclude))
    for name, _, problem in found:
        if problem:
            print(f"left out  {name}: {problem}")
    files = [{"name": name, "text": text} for name, text, problem in found if not problem]
    if not files:
        print("no notes to import")
        return 1
    url = (f"{args.url.rstrip('/')}/research/campaigns/"
           f"{urllib.parse.quote(args.campaign, safe='')}/knowledge/import")
    total = new = 0
    for batch in batches(files):
        body = {"files": batch, "dry_run": not args.write}
        if args.source:
            body |= {"source": args.source, "ref": args.ref}
        request = urllib.request.Request(url, json.dumps(body).encode(), {  # noqa: S310
            "Content-Type": "application/json", "X-API-Key": key})
        try:
            with urllib.request.urlopen(request, timeout=300) as answer:  # noqa: S310  # nosec B310
                report = json.load(answer)
        except urllib.error.HTTPError as exc:
            print(f"refused ({exc.code}): {exc.read(600).decode('utf-8', 'replace')}")
            return 1
        except urllib.error.URLError as exc:
            print(f"the orchestrator did not answer: {exc.reason}")
            return 1
        for item in report["files"]:
            print(f"{item['entries']:>5} entries, {item['new']:>5} new, {item['dead_ends']:>4} "
                  f"dead ends, {item['cited_places']:>4} places in code  {item['file']}")
            for skipped in item["skipped"]:
                print(f"      line {skipped['line']}: {skipped['why']}")
        total, new = total + report["entries"], new + report["new"]
    print(f"{len(files)} files, {total} entries, {new} new"
          + ("" if args.write else ". Nothing was recorded; add --write to import"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
