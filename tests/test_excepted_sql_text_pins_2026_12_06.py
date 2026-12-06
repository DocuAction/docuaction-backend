"""Executed text of the seven SQL statements that remain scanner exceptions.

`.github/security-exceptions.json` binds each excepted statement to a
fingerprint of its SOURCE (and of the same-file definitions it interpolates).
This file pins what that source EVALUATES to, which also covers a fragment
imported from another module. The fixture was captured from the tree before the
2026-12-06 changes. These statements produce invalid-NPI and verification
coverage counts, so their text must not move without a review.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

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
    assert registered == set(FIXTURE)
    assert se.APPROVED == "approved"


def test_no_request_value_can_reach_the_excepted_text():
    """Each statement is a module-level constant: it exists, fully formed, before any request."""
    from app.tefca_registry.rce import delivery_jobs, verification_coverage

    for text_ in FIXTURE.values():
        assert "{" not in text_ and "%s" not in text_ and "%(" not in text_
    assert isinstance(delivery_jobs._NPI_INVALID_COUNTS_SQL, str)
    assert isinstance(verification_coverage._STATE_ROWS_SQL, str)
