"""FMT-003 1.1.0 (PROPOSED variant, inert by default): ZIP prefix 201 is Virginia, not DC.

Every case here evaluates the rule the way a run that RESOLVED to 1.1.0 does
(`dataset[RULE_VERSIONS_KEY] = {"FMT-003": "1.1.0"}`). With no effective date
approved no run resolves to it, and the rule behaves as 1.0.0 / main: that, the
period gate and the version stamping are in
tests/test_fmt003_effective_date_protection_2026_12_05.py.

Defect (2026-12-05): the ZIP3 table put 201 inside a 200-205 "DC" range, so
valid Northern Virginia addresses such as 20152 Chantilly / VA were reported as
ZIP/state mismatches, and 20152 / DC was accepted.

Evidence for the corrected entry (recorded in the change note,
qa-evidence/2026-12-05-overnight-execution/agent03-usps/FMT-003_OPTION_B_CHANGE_NOTE.md):
USPS DMM labeling list L002 (effective 2026-12-01) labels 201 "DULLES VA 201";
Census 2020 ZCTA-to-county relationships place all 45 ZCTAs of 201 in
Virginia and none in DC. One of them, 20135, also crosses into West Virginia;
WV is deliberately NOT admitted (the same cross-border evidence is declined for
91 other prefixes) and stays a CEO opt-in.

Only prefix 201 changes. Everything else asserted here is behaviour that was
already there and is pinned so the correction cannot move it. The database-
backed check (a 201/DC finding does not hold a record) is in
test_zip_state_finding_not_correctable_2026_11_19.py, which CI's
isolation-postgres job runs.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json

import pytest

from app.tefca_registry.rce import quality_rules as qr

#: rule_config_hash() on origin/main 40c1c5b0 (FMT-003 1.0.0).
MAIN_RULE_CONFIG_HASH = "93c49ab818a0431a7aac74bdd68183acfc0975189e0aa3eabe2ceaead291dd81"
#: SHA-256 of the ZIP3 table on origin/main 40c1c5b0 with prefix 201 left out
#: (json of sorted [(prefix, sorted(states))]; 939 prefixes).
MAIN_TABLE_DIGEST_WITHOUT_201 = "f4000eefcef91de3783088eab3cffeee09e23cee1370e0dbfaa0b17867e38b55"


def _fmt003(zip_value: str, state: str):
    ctx = qr.RecordContext(line_number=2, parse_status="ok", field_count=41,
                           values={"address_postalCode": zip_value,
                                   "address_state": state},
                           dataset={qr.RULE_VERSIONS_KEY: {"FMT-003": qr.FMT_003_V1_1}})
    return qr.RULE_BY_ID["FMT-003"].evaluate(ctx) or []


def test_a_1_1_0_run_has_its_own_rule_config_hash(monkeypatch):
    # The registry is untouched (1.0.0, main's hash) ...
    assert qr.RULE_BY_ID["FMT-003"].version == "1.0.0"
    assert qr.rule_config_hash() == MAIN_RULE_CONFIG_HASH
    # ... and a run that resolved FMT-003 to 1.1.0 hashes differently,
    in_a_1_1_0_run = qr.rule_config_hash({"FMT-003": qr.FMT_003_V1_1})
    assert in_a_1_1_0_run != MAIN_RULE_CONFIG_HASH
    # exactly as a registry carrying FMT-003 at 1.1.0 would: the FMT-003
    # version alone moves the hash.
    bumped = tuple(dataclasses.replace(r, version="1.1.0") if r.rule_id == "FMT-003" else r
                   for r in qr.RULES)
    monkeypatch.setattr(qr, "RULES", bumped)
    assert qr.rule_config_hash() == in_a_1_1_0_run


def test_severity_authority_and_correctability_are_unchanged():
    rule = qr.RULE_BY_ID["FMT-003"]
    assert rule.severity() == qr.MEDIUM
    assert "FMT-003" in qr.NON_CORRECTABLE_RULES
    finding = _fmt003("20152", "DC")[0]
    assert finding.severity == qr.MEDIUM
    assert finding.correction_authority == qr.HUMAN_REQUIRED


def test_every_prefix_other_than_201_is_unchanged_from_main():
    table = {p: sorted(s) for p, s in qr._ZIP3_TO_STATES_V1_1.items() if p != 201}
    digest = hashlib.sha256(json.dumps(sorted(table.items())).encode()).hexdigest()
    assert len(table) == 939
    assert digest == MAIN_TABLE_DIGEST_WITHOUT_201


def test_prefix_201_is_virginia_only():
    assert qr._ZIP3_TO_STATES_V1_1[201] == frozenset({"VA"})
    # The 1.0.0 table is not touched by the variant.
    assert qr._ZIP3_TO_STATES[201] == {"DC"}
    # Set-typed and read-only; no prefix has more than one state.
    assert all(isinstance(s, frozenset) for s in qr._ZIP3_TO_STATES_V1_1.values())
    assert sum(1 for s in qr._ZIP3_TO_STATES_V1_1.values() if len(s) > 1) == 0
    with pytest.raises(TypeError):
        qr._ZIP3_TO_STATES_V1_1[201] = frozenset({"DC"})


@pytest.mark.parametrize("zip_value", ["20152", "20151", "20166", "20171", "20190",
                                       "20101", "20135", "20199", "20152-1234"])
def test_virginia_zips_in_201_are_consistent_with_va(zip_value):
    assert _fmt003(zip_value, "VA") == []


def test_lower_case_state_input_is_compared_upper_case():
    assert _fmt003("20152", "va") == []
    assert [f.issue_type for f in _fmt003("20152", "dc")] == ["ZIP_STATE_MISMATCH"]


@pytest.mark.parametrize("zip_value,state", [
    ("20099", "DC"),        # last ZIP of 200
    ("20001", "DC"),
    ("20200", "DC"),        # first ZIP of 202
    ("22030", "VA"),        # Fairfax, prefix 220
    ("14203", "NY"),
])
def test_consistent_pairs_at_the_boundaries_raise_nothing(zip_value, state):
    assert _fmt003(zip_value, state) == []


def test_a_201_zip_recorded_as_dc_is_reported_under_1_1_0():
    """No ZCTA of 201 lies in DC and USPS labels 201 to Dulles, VA, so a DC
    state on a 201 ZIP is a disagreement for a person to look at. It is
    reported, not corrected, and both values are kept."""
    result = _fmt003("20152", "DC")
    assert len(result) == 1
    finding = result[0]
    assert finding.issue_type == "ZIP_STATE_MISMATCH"
    assert finding.suggested_value is None
    assert finding.original_value == "20152 / DC"
    assert "normally allocated to VA," in finding.description


def test_20135_recorded_as_west_virginia_is_reported():
    """20135 (Bluemont) crosses into Jefferson County, WV per Census ZCTAs, but
    WV is not admitted for 201 (see module docstring), so 20135 / WV is
    reported for review exactly like a cross-border address in any of the 91
    other prefixes. Admitting it is a CEO opt-in."""
    assert [f.issue_type for f in _fmt003("20135", "WV")] == ["ZIP_STATE_MISMATCH"]


@pytest.mark.parametrize("zip_value,state", [
    ("20001", "VA"),        # DC ZIP recorded as VA: still reported
    ("20099", "VA"),
    ("20200", "VA"),
    ("20199", "DC"),        # last ZIP of 201 recorded as DC: now reported
    ("68001", "ME"),        # NE ZIP keyed as ME: still reported
    ("94761", "HI"),
])
def test_genuine_mismatches_are_reported(zip_value, state):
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
