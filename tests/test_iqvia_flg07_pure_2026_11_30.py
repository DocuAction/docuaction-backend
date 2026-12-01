"""FLG-07 per-record IQVIA advisory result: identifier decisions and outcome mapping (pure; synthetic)."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.tefca_registry.rce import iqvia_flg07 as flg

NPI_OK = "1982916078"          # Luhn-valid synthetic NPI (rce_traceability_support.NPI_REGISTERED)
NPI_BAD_CHECK = "1982916077"   # same digits, wrong check digit


def test_the_five_outcomes_are_exactly_flg07s():
    assert flg.OUTCOMES == ("MATCHED", "MISSING_IDENTIFIER", "NOT_FOUND", "AMBIGUOUS", "PROCESSING_ERROR")


@pytest.mark.parametrize("raw", [None, "", "   "])
def test_blank_submitted_npi_is_missing_identifier(raw):
    d = flg.classify_submitted(raw)
    assert d["outcome"] == flg.MISSING_IDENTIFIER and d["lookup"] is None
    assert d["basis"]["ccn_fallback"].startswith("NOT_APPLICABLE")


@pytest.mark.parametrize("raw,kind", [("1982916078,1234567893", "more than one value"),
                                      ("1982916078 1234567893", "more than one value"),
                                      ("198291607", "not a 10-digit NPI"), ("19829A6078", "not a 10-digit NPI")])
def test_malformed_values_are_processing_errors_and_never_repaired(raw, kind):
    d = flg.classify_submitted(raw)
    assert d["outcome"] == flg.PROCESSING_ERROR and d["lookup"] is None
    assert kind in d["reason"]
    assert "not repaired" in d["reason"]


def test_check_digit_failure_is_a_processing_error():
    d = flg.classify_submitted(NPI_BAD_CHECK)
    assert d["outcome"] == flg.PROCESSING_ERROR and d["lookup"] is None


def test_valid_npi_is_looked_up_as_submitted_and_whitespace_is_recorded_not_hidden():
    d = flg.classify_submitted(f" {NPI_OK} ")
    assert d["outcome"] is None and d["lookup"] == NPI_OK
    assert d["basis"]["submitted_had_outer_whitespace"] is True
    assert d["basis"]["submitted_masked"] == "******6078"
    assert NPI_OK not in str(d["basis"])                     # never the raw value
    assert d["basis"]["lookup_normalization"] == flg.LOOKUP_NORMALIZATION_TRIM
    assert d["basis"]["source_value_modified"] is False
    assert "Matching order" in d["basis"]["normalization_basis"]


@pytest.mark.parametrize("raw,masked", [("1234", "****"), ("N/A", "***"), ("12345", "*****"), ("", "")])
def test_short_values_are_fully_masked_never_stored_verbatim(raw, masked):
    assert flg.mask(raw) == masked
    assert flg.classify_submitted(raw)["basis"]["submitted_masked"] == masked


def test_submitted_npi_prefers_the_delivered_cell_over_the_stripped_column():
    assert flg.submitted_npi({"NPI": f" {NPI_OK} "}, NPI_OK) == f" {NPI_OK} "
    assert flg.submitted_npi({"NPI": ""}, None) == ""
    assert flg.submitted_npi({}, NPI_OK) == NPI_OK                 # partial/absent parse: fall back to column
    assert flg.submitted_npi(None, None) is None


def test_unpadded_value_records_no_normalization():
    d = flg.classify_submitted(NPI_OK)
    assert d["basis"]["lookup_normalization"] == flg.LOOKUP_NORMALIZATION_NONE
    assert d["basis"]["submitted_had_outer_whitespace"] is False


@pytest.mark.parametrize("raw", [f"{NPI_OK[:5]} {NPI_OK[5:]}", f"0{NPI_OK}", NPI_OK[1:]])
def test_trimming_never_extends_to_inner_characters_or_padding(raw):
    # Only SURROUNDING whitespace is removed; an inner space, extra digit or missing digit is never repaired.
    d = flg.classify_submitted(f" {raw} ")
    assert d["outcome"] == flg.PROCESSING_ERROR and d["lookup"] is None


@pytest.mark.parametrize("n,outcome", [(0, "NOT_FOUND"), (1, "MATCHED"), (2, "AMBIGUOUS"), (7, "AMBIGUOUS")])
def test_hco_record_count_maps_to_outcome(n, outcome):
    o = flg.outcome_for_count(n)
    assert o["outcome"] == outcome


def test_outcome_wording_never_claims_identity_or_noncompliance():
    assert "not identity confirmation" in flg.outcome_for_count(1)["reason"]
    assert "not evidence of noncompliance" in flg.outcome_for_count(0)["reason"]


def test_request_bounds():
    from app.tefca_registry.rce.iqvia_routes import Flg07Request
    import uuid
    ok = Flg07Request(intake_id=uuid.uuid4(), run_id="NOV2026-HCO-FLG07-R1", limit=5000, after_line=0)
    assert ok.limit == 5000
    for bad in ({"limit": 0}, {"limit": 5001}, {"run_id": "bad id!"}, {"after_line": -1}):
        with pytest.raises(ValidationError):
            Flg07Request(**{"intake_id": uuid.uuid4(), "run_id": "R1", **bad})


@pytest.mark.parametrize("status", ["field_count_mismatch", "unparseable"])
@pytest.mark.parametrize("raw", ["", NPI_OK])
def test_an_unparsed_line_is_a_processing_error_never_missing_or_looked_up(raw, status):
    d = flg.classify_submitted(raw, status)
    assert d["outcome"] == flg.PROCESSING_ERROR and d["lookup"] is None
    assert d["basis"]["parse_status"] == status


def test_max_page_never_exceeds_the_asyncpg_parameter_cap():
    # 14 bound columns per persisted row; the largest accepted page must still split under 32,767 parameters.
    cols = 14
    step = flg.rows_per_statement(cols)
    assert step * cols <= flg.ASYNCPG_MAX_PARAMS
    assert flg.rows_per_statement(10**6) == 1
    assert flg.MAX_LIMIT * cols > flg.ASYNCPG_MAX_PARAMS     # i.e. the sub-batching is load-bearing, not cosmetic


def test_outcome_table_is_migration_owned_and_registered_on_base():
    from app.core.database import Base
    from app.tefca_registry.rce import models  # noqa: F401  (registration point)
    from app.tefca_registry.rce.traceability_models import MIGRATION_OWNED_TABLES
    assert flg.TABLE in MIGRATION_OWNED_TABLES
    assert flg.TABLE in Base.metadata.tables


def test_model_constraints_pin_the_advisory_boundary():
    names = {c.name for c in flg.IqviaFlg07RecordOutcome.__table__.constraints}
    assert {"ck_iqvia_flg07_not_verification", "ck_iqvia_flg07_needs_review", "ck_iqvia_flg07_determination",
            "ck_iqvia_flg07_outcome", "uq_iqvia_flg07_snapshot_record_run"} <= names
