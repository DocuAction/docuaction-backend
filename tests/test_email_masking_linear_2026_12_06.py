"""E-mail masking takes time in step with the length of the text, and masks
exactly the addresses the EMAIL pattern defines.

The pattern stays in `PATTERNS` as the definition of the rule. It is applied
by a scanner that works outwards from each "@". These tests hold (a) the time
at the 50,000-character limit the engine applies to document text, for
e-mail masking and for every other rule in the file, and (b) that the scanner
and the pattern agree, match for match, on a broad sample. All data is
synthetic.
"""

from __future__ import annotations

import itertools
import random
import re
import time

import pytest

from app.services.pii_masking import PATTERNS, _email_spans, get_pii_report, mask_pii

pytestmark = [pytest.mark.regression, pytest.mark.security]

CAP = 50_000
EMAIL_PATTERN = next(pattern for pattern, _token, kind in PATTERNS if kind == "EMAIL")
TOKEN = "[EMAIL_REDACTED]"

UNITS = ["12-", "1", "a", "a.", "a-", "a_", "%", "+", ".", "-", "_", "a@", "@a", "a@a", "a@a.", "a.a@",
         "x@y.c", "x@y.co1", "a@b.cc_", "a|", "a.a|", "1 ", "(1", "+1 ", "1234-", "123 ", "1.1.",
         "DOB ", "DOB:", "MRN#", "DL#A", "Drivers License ", "account ", "acct#", "routing ", "ABA ",
         "passport#A", "Medical Record ", "EIN ", "Tax ID ", "A1", " ", ":", "#", "é", "aé"]
TAILS = ["", "@", "@a", "@a.b", " 1", "9", "x"]


def _fill(unit, tail=""):
    return (unit * (CAP // len(unit) + 1))[:CAP - len(tail)] + tail


def _reference(text):
    return [m.span() for m in re.finditer(EMAIL_PATTERN, text, re.IGNORECASE)]


# ── time ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("unit", UNITS)
def test_masking_a_full_size_text_is_fast_whatever_it_repeats(unit):
    """Every rule, through mask_pii, on 50,000 characters of one repeated
    unit with each tail. Each call used to be able to take many seconds."""
    for tail in TAILS:
        text = _fill(unit, tail)
        started = time.perf_counter()
        mask_pii(text, log_types=False)
        elapsed = time.perf_counter() - started
        assert elapsed < 1.0, f"{elapsed:.2f}s for unit {unit!r} tail {tail!r}"


def test_the_report_is_fast_on_a_full_size_text():
    text = _fill("12-", "@")
    started = time.perf_counter()
    get_pii_report(text)
    assert time.perf_counter() - started < 1.0


def test_e_mail_time_grows_in_step_with_length():
    def best(n):
        text = ("12-" * n)[:n] + "@"
        times = []
        for _ in range(3):
            started = time.perf_counter()
            _email_spans(text)
            times.append(time.perf_counter() - started)
        return min(times)

    small, large = best(50_000), best(500_000)
    # Ten times the text: linear gives about 10x, quadratic about 100x.
    assert large < max(small, 1e-3) * 40
    assert large < 2.0


@pytest.mark.parametrize("kind", sorted({kind for _p, _t, kind in PATTERNS if kind != "EMAIL"}))
def test_every_other_rule_is_fast_on_the_same_worst_case_inputs(kind):
    rules = [pattern for pattern, _token, k in PATTERNS if k == kind]
    for unit in UNITS:
        for tail in ("", "@", " 1", "9"):
            text = _fill(unit, tail)
            for rule in rules:
                started = time.perf_counter()
                re.findall(rule, text, re.IGNORECASE)
                elapsed = time.perf_counter() - started
                assert elapsed < 1.0, f"{kind}: {elapsed:.2f}s for unit {unit!r} tail {tail!r}"


# ── same addresses as the pattern ────────────────────────────────────────────

MASKED = [
    "a@b.co", "first.last@example.org", "a+tag@sub.example.co.uk", "A_B%c-d@EXAMPLE.COM",
    "write to someone@example.org today", "<someone@example.org>", "mailto:someone@example.org,",
    "x@y.zz and p@q.rr", "a@b.com.x@c.org", "..a@b.cc", "-a@b.cc", "é.a@b.cc", "a@b.c|d",
    "a@-.cc", "a@b..cc", "1@2.aa", "a@b.cc.", "a@b.cc-", "a@b.cc)", "\"a@b.cc\"", "a@b.cc\nc@d.ee",
    "name@host.example.museum", "a.b.c@d.e.ff", "ſ@b.cc", "K@b.cc",
]
NOT_MASKED = [
    "", "a", "@", "a@", "@b.cc", "a@b", "a@b.c", "a@b.c1", "a@.c", "a b@c", "a@b.cc1", "a@b.cc_",
    "a@b,cc", "a @b.cc", "a@ b.cc", "@@b.cc", "é@b.cc", "%@", "user at example dot org",
    "12-12-12-12", "a.b.c.d", "a@b@c", "price 5@each", "a@b.c|",
]


@pytest.mark.parametrize("text", MASKED)
def test_addresses_the_pattern_matches_are_masked_the_same_way(text):
    reference = _reference(text)
    assert reference, "sample is not matched by the pattern"
    assert _email_spans(text) == reference
    masked, count = mask_pii(text, log_types=False)
    assert TOKEN in masked and count >= len(reference)
    assert masked.count(TOKEN) == len(reference)
    assert re.sub(EMAIL_PATTERN, TOKEN, text, flags=re.IGNORECASE).count(TOKEN) == len(reference)


@pytest.mark.parametrize("text", NOT_MASKED)
def test_text_the_pattern_does_not_match_is_not_masked_as_e_mail(text):
    assert _reference(text) == []
    assert _email_spans(text) == []
    assert TOKEN not in mask_pii(text, log_types=False)[0]


def test_same_matches_as_the_pattern_on_every_short_string():
    """Every string of up to six characters over an alphabet with one member
    of each kind of character the pattern tells apart."""
    alphabet = ["a", "1", ".", "-", "_", "%", "@", "|", " ", "é"]
    compared = 0
    for size in range(0, 7):
        for chars in itertools.product(alphabet, repeat=size):
            text = "".join(chars)
            assert _email_spans(text) == _reference(text), repr(text)
            compared += 1
    assert compared == sum(len(alphabet) ** n for n in range(0, 7))


def test_same_matches_as_the_pattern_on_random_text():
    rng = random.Random(20261206)
    pieces = ["a", "b", "Z", "0", "9", ".", "..", "-", "_", "%", "+", "@", "@@", "|", " ", "\n", "\t",
              ",", ";", "(", ")", "<", ">", "é", "ſ", "K", "com", "org", "x1", "user", "example", "a.b",
              "@b.cc", "a@", ".co", "é@", "1@2.aa", "name@host.example.org"]
    for _ in range(20_000):
        text = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 14)))
        assert _email_spans(text) == _reference(text), repr(text)


def test_same_result_as_the_pattern_on_document_like_text():
    rng = random.Random(7)
    words = ["The", "vendor", "contact", "is", "at", "office", "see", "also", "invoice", "42", "page",
             "a.b@example.org", "x_y+z@sub.example.com", "broken@", "@nobody", "p@q", "p@q.r",
             "sales@example.co.uk.", "(help@example.org)", "A@B.CC", "12-34", "e.g.", "v1.2-rc"]
    for _ in range(300):
        text = " ".join(rng.choice(words) for _ in range(rng.randint(5, 120)))
        assert _email_spans(text) == _reference(text)
        assert mask_pii(text, log_types=False)[0].count(TOKEN) == len(_reference(text))


def test_the_replacement_text_is_exactly_what_the_pattern_would_produce():
    text = "To a.b@example.org, cc x@y.zz; not p@q or @r.ss. Then a@b.com.x@c.org!"
    expected = re.sub(EMAIL_PATTERN, TOKEN, text, flags=re.IGNORECASE)
    spans = _email_spans(text)
    rebuilt, position = [], 0
    for start, end in spans:
        rebuilt += [text[position:start], TOKEN]
        position = end
    rebuilt.append(text[position:])
    assert "".join(rebuilt) == expected
    assert mask_pii(text, log_types=False) == (expected, len(spans))


def test_the_report_lists_the_same_e_mail_locations_as_the_pattern():
    text = "a.b@example.org and x@y.zz"
    listed = [(loc["start"], loc["end"]) for loc in get_pii_report(text)["locations"]
              if loc["type"] == "EMAIL"]
    assert listed == _reference(text)
