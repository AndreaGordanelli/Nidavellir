"""Masking secrets in untrusted text takes time proportional to its length.

A target's answer and an agent's command are masked on the API's event loop, so a
pattern that rescans its input would let either of them stop the whole API.
"""
import time

import pytest

import spans
from redaction import MASK, redact

# Each took from several seconds to hours with a pattern that rescans.
HOSTILE = {
    "repeated token": "token" * 20_000,
    "hex dump": "deadbeef" * 12_500,
    "token without a value": "token " * 16_000,
    "blank after a key": "token" + " " * 100_000,
    "blank lines": "\n" * 100_000,
    "blank lines after a header name": "cookie" + "\n" * 100_000,
    "unfinished JWTs": "eyJaaaaa-" * 11_000,
    "unfinished JWTs with a dot": "eyJaaaaa-" * 11_000 + ".aaaaa",
}


@pytest.mark.parametrize("text", HOSTILE.values(), ids=HOSTILE)
def test_masking_is_not_slowed_down_by_its_input(text):
    started = time.process_time()
    spans.redact_preview(text)
    assert time.process_time() - started < 2


@pytest.mark.parametrize("text, masked", [
    ("url=token=abc", f"url=token={MASK}"),
    ("db.my-password_2: hunter2, next", f"db.my-password_2: {MASK}, next"),
    ('{"api_key": "a b c", "n": 1}', f'{{"api_key": {MASK}, "n": 1}}'),
    ("a=1;secret='x y'", f"a=1;secret={MASK}"),
    ("the token expired", "the token expired"),
])
def test_keys_are_still_masked(text, masked):
    assert redact(text) == masked


def test_header_lines_and_embedded_jwts_are_still_masked():
    jwt = ".".join(["eyJ" + "a" * 9, "b" * 9, "c" * 9])
    assert spans.redact_preview(f"id-{jwt} end") == f"id-{MASK} end"
    assert spans.redact_preview("\n\n  Cookie: a=b\r\nX: 1") == f"\n\n  Cookie: {MASK}\nX: 1"
