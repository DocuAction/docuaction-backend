"""Executed text of seven SQL statements that are, or were, scanner exceptions.

`.github/security-exceptions.json` binds each excepted statement to a
fingerprint of its SOURCE (and of the same-file definitions it interpolates).
This file pins what that source EVALUATES to, which also covers a fragment
imported from another module. The fixture was captured from the tree before the
2026-12-06 changes. These statements produce invalid-NPI and verification
coverage counts, so their text must not move without a review.

One of the seven, `delivery_jobs._NPI_INVALID_COUNTS_SQL`, is no longer an
exception: it is written out as a plain literal. Its pin stays, and a further
test keeps the literal equal to what its generator returns.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

#: Pinned here but no longer excepted (a plain literal since 2026-12-06).
WRITTEN_OUT = {"delivery_jobs:_NPI_INVALID_COUNTS_SQL"}
FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "excepted_sql_text_2026_12_06.json")
                     .read_text(encoding="utf-8"))


@pytest.mark.parametrize("key", sorted(FIXTURE))
def test_excepted_statement_text_is_unchanged(key):
    from app.tefca_registry.rce import delivery_jobs, verification_coverage

    module_name, attribute = key.split(":")
    module = {"delivery_jobs": delivery_jobs, "verification_coverage": verification_coverage}[module_name]
    assert getattr(module, attribute) == FIXTURE[key]


def test_every_registered_sql_exception_has_a_text_pin():
    from scripts.ci import scanner_exceptions as se

    repo = Path(__file__).resolve().parents[1]
    doc = json.loads((repo / ".github/security-exceptions.json").read_text(encoding="utf-8"))
    registered = {f"{Path(e['path']).stem}:{s['symbol']}"
                  for e in doc["bandit"] if e["rule"] == "B608" for s in e["sites"]}
    assert registered == set(FIXTURE) - WRITTEN_OUT
    assert se.APPROVED == "approved"


def test_the_written_out_statement_has_no_marker_and_equals_its_generator():
    import ast

    from app.tefca_registry.rce import delivery_jobs

    generated = f"mod({delivery_jobs._luhn_sum_sql('v')}, 10) = 0"
    assert delivery_jobs._NPI_INVALID_COUNTS_SQL.count(generated) == 1
    source = Path(delivery_jobs.__file__).read_text(encoding="utf-8")
    assignment = next(n for n in ast.parse(source).body if isinstance(n, ast.Assign)
                      and getattr(n.targets[0], "id", "") == "_NPI_INVALID_COUNTS_SQL")
    # a plain string literal: nothing is formatted, joined or concatenated at run time
    assert isinstance(assignment.value, ast.Constant) and isinstance(assignment.value.value, str)
    assert "BEX-B608-07" not in source


def test_no_request_value_can_reach_the_excepted_text():
    """Each statement is a module-level constant: it exists, fully formed, before any request.
    (Restored 2026-12-06; it was dropped by mistake when one statement became a literal.)"""
    import ast

    from app.tefca_registry.rce import delivery_jobs, verification_coverage

    assert len(FIXTURE) == 7
    for text_ in FIXTURE.values():
        assert "{" not in text_ and "%s" not in text_ and "%(" not in text_
    assert isinstance(delivery_jobs._NPI_INVALID_COUNTS_SQL, str)
    assert isinstance(verification_coverage._STATE_ROWS_SQL, str)
    # every pinned name is bound by a statement directly in its module body, not inside a function
    for key in FIXTURE:
        module_name, attribute = key.split(":")
        module = {"delivery_jobs": delivery_jobs, "verification_coverage": verification_coverage}[module_name]
        body = ast.parse(Path(module.__file__).read_text(encoding="utf-8")).body
        assert [n for n in body if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == attribute], key
