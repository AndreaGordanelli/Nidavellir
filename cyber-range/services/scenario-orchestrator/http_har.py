"""The HTTP ledger as a HAR 1.2 file, for browser developer tools and HTTP proxies.

The file leaves the platform, so credentials are withheld: request headers that are not
plainly harmless, cookie values, values whose name looks sensitive, and every other copy
of a credential the exported requests carried. A secret that nothing identifies as one
can remain in a body.
"""
from __future__ import annotations

import base64
import binascii
import re
import string
import urllib.parse
from datetime import datetime, timedelta, timezone

import http_accounts
import http_comparisons
import http_transactions
import redaction

BODY_CHARS = 64 * 1024  # of each request and response body
WITHHELD = "[withheld]"
SHOWN_HEADERS = http_comparisons.EDITABLE_HEADERS | {
    "accept-encoding", "accept-language", "cache-control", "content-length", "host",
    "if-modified-since", "if-none-match", "user-agent"}
# A credential is matched by its words, so the work grows with the text and not with the
# number of credentials. Shorter words are too common to withhold.
_WORD_CHARS = string.ascii_letters + string.digits + "_-"
_WORD = re.compile(r"[A-Za-z0-9_-]{8,}")
_SENSITIVE = re.compile(redaction._SENSITIVE_TOKENS + r"|auth|session|csrf", re.IGNORECASE)


def _credentials(envelope: dict) -> set[str]:
    """The words of every credential one exchange carried."""
    request, response = envelope.get("request") or {}, envelope.get("response") or {}
    values = [value.split(";", 1)[0].partition("=")[2]
              for value in response.get("set_cookies") or []]
    for name, value in (request.get("headers") or {}).items():
        if name.lower() == "cookie":
            values += [pair.partition("=")[2] for pair in value.split(";")]
        elif name.lower() in http_accounts.CREDENTIALS or _SENSITIVE.search(name):
            scheme, _, rest = value.strip().partition(" ")
            values.append(rest or scheme)
            if scheme.lower() == "basic":
                try:
                    values.append(base64.b64decode(rest).decode().partition(":")[2])
                except (binascii.Error, ValueError):
                    pass
    return {word for value in values for text in (value, urllib.parse.unquote(value))
            for word in _WORD.findall(text)}


def _mask(text: str, secrets: set[str]) -> str:
    return redaction.redact(_WORD.sub(
        lambda match: WITHHELD if match.group() in secrets else match.group(), text))


def _body(body, secrets: set[str]) -> tuple[str, bool]:
    text = body if isinstance(body, str) else ""
    clipped = len(text) > BODY_CHARS
    if clipped:  # without the word the cut fell in: half a credential is not recognised
        text = text[:BODY_CHARS].rstrip(_WORD_CHARS)
    return _mask(text, secrets), clipped


def _pairs(mapping: dict) -> list[dict]:
    return [{"name": name, "value": value} for name, value in mapping.items()]


def _entry(step: dict, manifest: dict, envelope: dict, secrets: set[str]) -> dict:
    request, response = envelope.get("request") or {}, envelope.get("response") or {}
    sent = {name: _mask(value, secrets) if name.lower() in SHOWN_HEADERS else WITHHELD
            for name, value in (request.get("headers") or {}).items()}
    params = {name: WITHHELD if _SENSITIVE.search(name) else _mask(value, secrets)
              for name, value in (request.get("params") or {}).items()}
    # The ledger names the node, not the address and scheme the platform reached it by.
    url = f"http://{request.get('node')}{_mask(request.get('path') or '/', secrets)}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    received = {name: _mask(value, secrets) for name, value in
                http_comparisons._response_headers(response.get("headers") or {}).items()}
    version = response.get("http_version") or "unknown"
    elapsed = step.get("elapsed_ms") or 0
    ended = datetime.fromisoformat(step["at"]).replace(tzinfo=timezone.utc)
    text, clipped = _body(response.get("body"), secrets)
    content = {"size": response.get("body_bytes") or 0, "text": text,
               "mimeType": received.get("content-type") or "application/octet-stream"}
    if clipped or response.get("truncated"):
        content["comment"] = "Only the beginning of the body is here."
    result = {
        "startedDateTime": (ended - timedelta(milliseconds=elapsed)).isoformat(),
        "time": elapsed,
        "request": {"method": request.get("method") or "GET", "url": url, "httpVersion": version,
                    "cookies": [], "headers": _pairs(sent), "queryString": _pairs(params),
                    "headersSize": -1, "bodySize": len((request.get("body") or "").encode())},
        "response": {"status": response.get("status") or 0,
                     "statusText": response.get("reason") or "", "httpVersion": version,
                     "cookies": [], "headers": _pairs(received), "content": content,
                     "redirectURL": received.get("location") or "",
                     "headersSize": -1, "bodySize": response.get("body_bytes") or 0},
        "cache": {}, "timings": {"send": 0, "wait": elapsed, "receive": 0},
        "_digest": manifest["digest"], "_actor": step["actor"],
        "_account": step["account"], "_hypothesis": step["hypothesis_id"]}
    if request.get("body"):
        posted, clipped = _body(request["body"], secrets)
        kind = next((value for name, value in sent.items() if name.lower() == "content-type"),
                    "application/octet-stream")
        result["request"]["postData"] = {"mimeType": kind, "text": posted}
        if clipped:
            result["request"]["postData"]["comment"] = "Only the beginning of the body is here."
    return result


def _stored(arena_id: str, steps: list[dict]):
    """One stored exchange in memory at a time. A body gone from the store is left out."""
    for step in steps:
        try:
            yield step, *http_transactions.get(arena_id, step["digest"] or "")
        except http_transactions.HttpTransactionError:
            continue


def build(arena_id: str, steps: list[dict], *, total: int) -> dict:
    """``steps`` are ledger rows, oldest first; ``total`` is how many matched."""
    secrets = {word for *_, envelope in _stored(arena_id, steps)
               for word in _credentials(envelope)}
    entries = [_entry(*exchange, secrets) for exchange in _stored(arena_id, steps)]
    return {"log": {
        "version": "1.2", "creator": {"name": "Nidavellir", "version": "1"},
        "comment": f"{len(entries)} of {total} matching requests of arena {arena_id}. Credentials "
                   "are withheld. A body can still hold a secret: check it before sharing.",
        "entries": entries}}
