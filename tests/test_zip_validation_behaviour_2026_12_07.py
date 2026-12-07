"""ZIP validation as it behaves today (FMT-001, FMT-003, REQ-003). Tests only.

Every case evaluates the rules the way a DEFAULT run does: no per-run rule
versions, so FMT-003 is 1.0.0. The inert 1.1.0 variant has its own tests
(test_fmt003_prefix_201_2026_12_05.py, test_fmt003_effective_date_protection_2026_12_05.py).

What FMT-003 is: a check of the first THREE digits against a table in
quality_rules.py with one state per listed prefix. It is not a five-digit
reference, and the repository holds no authoritative five-digit ZIP/state
reference. A finding is a prompt for a person to look, not proof that an
address is invalid, and no finding is not proof that it is valid.

Where today's result is judged wrong or incomplete, the wanted result is written
as a strict xfail. Changing a rule is a methodology decision and is not made
here. If a rule changes, the strict xfail turns into a failure and the case has
to be revisited.
"""
from __future__ import annotations

import pytest

from app.tefca_registry.rce import quality_rules as qr

ZIP_RULES = ("FMT-001", "FMT-003")


def _context(zip_value: str, state: str) -> qr.RecordContext:
    return qr.RecordContext(
        line_number=2, parse_status="ok", field_count=41,
        values={"address_line": "1 Main St", "address_city": "Anytown",
                "address_state": state, "address_postalCode": zip_value},
        dataset={})


def _run(rule_id: str, zip_value: str, state: str):
    return qr.RULE_BY_ID[rule_id].evaluate(_context(zip_value, state)) or []


def _types(rule_id: str, zip_value: str, state: str):
    return [f.issue_type for f in _run(rule_id, zip_value, state)]


# ── consistent pairs ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("zip_value,state", [
    ("68047", "NE"),
    ("68047-1234", "NE"),
    ("680471234", "NE"),
    (" 68047 ", "ne"),
])
def test_68047_in_nebraska_raises_nothing(zip_value, state):
    assert _run("FMT-003", zip_value, state) == []


@pytest.mark.xfail(strict=True, reason=(
    "FMT-003 1.0.0 lists prefix 201 as DC, so a Northern Virginia ZIP recorded "
    "as VA is reported. The 1.1.0 correction exists and is not activated."))
def test_20152_in_virginia_should_raise_nothing():
    assert _run("FMT-003", "20152", "VA") == []


@pytest.mark.xfail(strict=True, reason=(
    "FMT-003 1.0.0 lists prefix 201 as DC, so 20152 recorded as DC is accepted."))
def test_20152_recorded_as_dc_should_be_reported():
    assert _types("FMT-003", "20152", "DC") == ["ZIP_STATE_MISMATCH"]


# ── invalid ZIP/state combinations ───────────────────────────────────────────

@pytest.mark.parametrize("zip_value,state", [
    ("68047", "ME"),
    ("68047", "IA"),
    ("68047-1234", "VA"),
    ("20152", "CA"),
    ("10001", "CA"),
    ("90210", "NY"),
])
def test_a_pair_that_disagrees_is_reported_and_not_corrected(zip_value, state):
    (finding,) = _run("FMT-003", zip_value, state)
    assert finding.issue_type == "ZIP_STATE_MISMATCH"
    assert finding.correction_authority == qr.HUMAN_REQUIRED
    assert finding.suggested_value is None
    assert finding.original_value == f"{zip_value} / {state}"


@pytest.mark.parametrize("zip_value,state", [
    ("00000", "NY"),        # prefix 000
    ("00601", "NY"),        # prefix 006: Puerto Rico range, not in the table
    ("96910", "CA"),        # prefix 969: Guam range, not in the table
])
def test_a_prefix_the_table_does_not_list_is_not_checked(zip_value, state):
    """Deliberate: the table is partial and an unlisted prefix says nothing.
    Silence here is "not checked", never "valid"."""
    assert _run("FMT-003", zip_value, state) == []


# ── five-digit ZIPs that do not follow their prefix ──────────────────────────

def test_the_table_holds_one_state_per_prefix():
    """So it cannot express a ZIP that serves addresses in two states."""
    assert all(len(states) == 1 for states in qr._ZIP3_TO_STATES.values())


@pytest.mark.xfail(strict=True, reason=(
    "A prefix table cannot hold an individual ZIP that differs from its prefix "
    "or crosses a state line. These are commonly cited examples; they are not "
    "confirmed against a licensed USPS five-digit reference."))
@pytest.mark.parametrize("zip_value,state", [
    ("42223", "TN"),        # Fort Campbell, KY/TN
    ("06390", "NY"),        # Fishers Island
    ("05501", "MA"),        # prefix 055 listed as VT
    ("73301", "TX"),        # prefix 733 listed as OK
])
def test_a_cross_state_or_exception_zip_should_not_be_reported(zip_value, state):
    assert _run("FMT-003", zip_value, state) == []


# ── missing ZIP ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("zip_value", ["", "   "])
def test_a_missing_zip_is_an_incomplete_address_not_a_mismatch(zip_value):
    assert _run("FMT-001", zip_value, "NE") == []
    assert _run("FMT-003", zip_value, "NE") == []
    (finding,) = _run("REQ-003", zip_value, "NE")
    assert finding.issue_type == "INCOMPLETE_ADDRESS"
    assert finding.field_name == "address_postalCode"


# ── short and malformed ZIPs ─────────────────────────────────────────────────

def test_a_four_digit_zip_is_offered_a_leading_zero():
    (finding,) = _run("FMT-001", "2718", "MA")
    assert finding.suggested_value == "02718"
    assert finding.correction_authority == qr.AUTO_SAFE
    assert _run("FMT-003", "2718", "MA") == []


@pytest.mark.xfail(strict=True, reason=(
    "FMT-001 pads any run of digits shorter than five, including one or two "
    "digits, and marks the result safe to apply automatically. The lowest ZIP "
    "in use starts with two zeros, so such a value did not just lose zeros."))
@pytest.mark.parametrize("zip_value", ["5", "27"])
def test_a_one_or_two_digit_value_should_not_be_auto_corrected(zip_value):
    assert all(f.correction_authority != qr.AUTO_SAFE
               for f in _run("FMT-001", zip_value, "MA"))


MALFORMED = [
    ("ABCDE", "NE"),
    ("68O47", "NE"),        # letter O keyed for zero
    ("68047 1234", "NE"),   # space instead of hyphen
    ("123456", "NY"),       # six digits, read as prefix 123
]


@pytest.mark.parametrize("zip_value,state", MALFORMED)
def test_a_malformed_zip_currently_raises_nothing(zip_value, state):
    for rule_id in (*ZIP_RULES, "REQ-003"):
        assert _run(rule_id, zip_value, state) == []


@pytest.mark.xfail(strict=True, reason=(
    "No ZIP rule reports a postal code that is not five or nine digits."))
@pytest.mark.parametrize("zip_value,state", MALFORMED)
def test_a_malformed_zip_should_be_reported(zip_value, state):
    assert any(_run(rule_id, zip_value, state) for rule_id in ZIP_RULES)


def test_a_state_that_is_not_a_usps_code_is_left_to_the_state_rule():
    assert _run("FMT-003", "68047", "XX") == []
    assert _types("FMT-002", "68047", "XX") == ["STATE_NOT_USPS_CODE"]
