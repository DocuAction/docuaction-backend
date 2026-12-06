"""FMT-003 1.1.0: ZIP prefix 201 is Virginia (and West Virginia), not DC.

Defect (2026-12-05): the ZIP3 table put 201 inside a 200-205 "DC" range, so
valid Northern Virginia addresses such as 20152 Chantilly / VA were reported as
ZIP/state mismatches, and 20152 / DC was accepted.

Evidence for the corrected entry (recorded in the change note,
qa-evidence/2026-12-05-overnight-execution/agent03-usps/FMT-003_OPTION_B_CHANGE_NOTE.md):
USPS DMM labeling list L002 (effective 2026-12-01) labels 201 "DULLES VA 201";
Census 2020 ZCTA-to-county relationships place all 45 ZCTAs of 201 in
Virginia, with 20135 also partly in West Virginia, and none in DC.

Only prefix 201 changes. Everything else asserted here is behaviour that was
already there and is pinned so the correction cannot move it.
"""
from __future__ import annotations

import pytest

from app.tefca_registry.rce import quality_rules as qr


def _fmt003(zip_value: str, state: str):
    ctx = qr.RecordContext(line_number=2, parse_status="ok", field_count=41,
                           values={"address_postalCode": zip_value,
                                   "address_state": state})
    return qr.RULE_BY_ID["FMT-003"].evaluate(ctx) or []


def test_the_rule_version_moved_so_the_config_hash_shows_the_change():
    assert qr.RULE_BY_ID["FMT-003"].version == "1.1.0"
    # Severity, authority and correctability are unchanged.
    assert qr.RULE_BY_ID["FMT-003"].severity() == qr.MEDIUM
    assert "FMT-003" in qr.NON_CORRECTABLE_RULES


@pytest.mark.parametrize("zip_value", ["20152", "20151", "20166", "20171", "20190",
                                       "20101", "20152-1234"])
def test_northern_virginia_zips_in_201_are_consistent_with_va(zip_value):
    assert _fmt003(zip_value, "VA") == []


def test_20135_which_crosses_into_west_virginia_is_consistent_with_either_state():
    assert _fmt003("20135", "VA") == []
    assert _fmt003("20135", "WV") == []


def test_a_201_zip_recorded_as_dc_is_now_reported():
    """No ZCTA of 201 lies in DC and USPS labels 201 to Dulles, VA, so a DC
    state on a 201 ZIP is a disagreement for a person to look at. It is
    reported, not corrected, and both values are kept."""
    result = _fmt003("20152", "DC")
    assert len(result) == 1
    finding = result[0]
    assert finding.issue_type == "ZIP_STATE_MISMATCH"
    assert finding.correction_authority == qr.HUMAN_REQUIRED
    assert finding.suggested_value is None
    assert finding.original_value == "20152 / DC"
    assert "VA/WV" in finding.description


@pytest.mark.parametrize("prefix", [200, 202, 203, 204, 205])
def test_the_other_dc_prefixes_are_unchanged(prefix):
    assert qr._ZIP3_TO_STATES[prefix] == {"DC"}


def test_only_prefix_201_changed():
    assert qr._ZIP3_TO_STATES[201] == {"VA", "WV"}
    assert len(qr._ZIP3_TO_STATES) == 940
    assert sum(1 for states in qr._ZIP3_TO_STATES.values() if len(states) > 1) == 1


@pytest.mark.parametrize("zip_value,state", [
    ("20001", "DC"),        # DC still consistent
    ("22030", "VA"),        # Fairfax, prefix 220
    ("14203", "NY"),
])
def test_consistent_pairs_elsewhere_still_raise_nothing(zip_value, state):
    assert _fmt003(zip_value, state) == []


@pytest.mark.parametrize("zip_value,state", [
    ("20001", "VA"),        # DC ZIP recorded as VA: still reported
    ("68001", "ME"),        # NE ZIP keyed as ME: still reported
    ("94761", "HI"),
])
def test_genuine_mismatches_are_still_reported(zip_value, state):
    assert [f.issue_type for f in _fmt003(zip_value, state)] == ["ZIP_STATE_MISMATCH"]


@pytest.mark.parametrize("zip_value,state,expected", [
    # Not changed by 1.1.0 (no authoritative state evidence obtained for these
    # prefixes; listed in the change note):
    ("05501", "MA", 1),     # prefix 055 still listed as VT
    ("73301", "TX", 1),     # prefix 733 still listed as OK
    # Malformed / 4-digit ZIPs: unchanged behaviour, recorded not endorsed.
    ("2015", "VA", 1),      # zero-padded to 02015 -> MA
    ("ABCDE", "VA", 0),     # not digits: FMT-003 says nothing
    ("", "VA", 0),
    ("20152", "XX", 0),     # not a USPS state code: FMT-002's finding
])
def test_behaviour_left_unchanged_on_purpose(zip_value, state, expected):
    assert len(_fmt003(zip_value, state)) == expected
