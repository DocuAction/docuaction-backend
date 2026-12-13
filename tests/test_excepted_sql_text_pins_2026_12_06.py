"""Executed text of seven SQL statements that were once scanner exceptions.

The fixture was captured from the tree before the 2026-12-06 changes and has not
been edited since. All seven are now plain string literals with no inline
suppression; each must still equal its fixture entry EXACTLY (byte for byte, no
whitespace normalisation). These statements produce invalid-NPI and verification
coverage counts, so their text must not move without a review.

Written out, some of them repeat a block that used to be interpolated. The last
tests here hold those copies to one text.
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


def test_the_pinned_statements_are_unmarked_literals_with_no_registered_exception():
    import ast

    from app.tefca_registry.rce import delivery_jobs, verification_coverage

    repo = Path(__file__).resolve().parents[1]
    doc = json.loads((repo / ".github/security-exceptions.json").read_text(encoding="utf-8"))
    assert [e for e in doc["bandit"] if e["rule"] == "B608"] == []
    modules = {"delivery_jobs": delivery_jobs, "verification_coverage": verification_coverage}
    for key in FIXTURE:
        module_name, attribute = key.split(":")
        source = Path(modules[module_name].__file__).read_text(encoding="utf-8")
        node = next(n for n in ast.parse(source).body if isinstance(n, ast.Assign)
                    and getattr(n.targets[0], "id", "") == attribute)
        assert isinstance(node.value, ast.Constant) and isinstance(node.value.value, str), key
    assert "nosec" not in Path(verification_coverage.__file__).read_text(encoding="utf-8")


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


def test_the_repeated_blocks_are_one_text():
    """The drill-down reuses EVIDENCE_ROWS_CTE_SQL, so its count equals the card's only while
    the aggregate statement holds that same block."""
    from app.tefca_registry.rce import verification_coverage as vc

    assert vc.EVIDENCE_ROWS_CTE_SQL in vc._COVERAGE_COUNTS_SQL
    assert vc._SAM_LEG_COUNTS_SQL.startswith(vc._SAM_LEG_ROWS_CTE)
    assert vc._SAM_LEG_ENTITIES_SQL.startswith(vc._SAM_LEG_ROWS_CTE)
    for statement, case in ((vc.EVIDENCE_ROWS_CTE_SQL, vc._SOURCE_CASE),
                            (vc._SAM_LEG_ROWS_CTE, vc._SOURCE_CASE),
                            (vc._STATE_ROWS_SQL, vc._STATE_SOURCE_CASE)):
        for column in ("v.source", "d.source"):
            assert case.format(col=column) in statement
    for statement in (vc.EVIDENCE_ROWS_CTE_SQL, vc._SAM_LEG_ROWS_CTE, vc._STATE_ROWS_SQL):
        assert vc._DISABLED_ROW_SQL in statement
        assert f"'{vc.NOT_ATTEMPTED_DISABLED}'" in statement
