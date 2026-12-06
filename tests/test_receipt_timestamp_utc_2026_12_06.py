"""Receipt timestamps are normalised to UTC for storage (2026-12-06).

A `received_date` submitted with an offset used to reach the driver as an aware
datetime and fail the job INSERT, after the original had been preserved. It is
now converted to UTC; a value without an offset is stored as written, as before;
what was submitted is kept.

No database is needed here. The database-backed cases (the stored column, the
job, the audit row, nothing preserved on refusal) are in
tests/test_delivery_runner_events.py, which CI's isolation-postgres job runs.
"""
from __future__ import annotations

import inspect
from datetime import datetime

import pytest
from fastapi import HTTPException

from app.core.logging_config import sanitize_stored_error_tree
from app.tefca_registry.rce import delivery_jobs as jobs
from app.tefca_registry.rce import delivery_routes as routes
from app.tefca_registry.rce import receipt_time as rt
from app.tefca_registry.rce.delivery_job_model import RceDeliveryJob


# ── a value without an offset: unchanged ─────────────────────────────────────

@pytest.mark.parametrize("raw", [
    "2026-09-01", "2026-09-01T10:15:00", "2026-09-01 10:15:00", "2026-09-01T23:59:59.123456",
])
def test_a_value_without_an_offset_is_stored_exactly_as_before(raw):
    received = rt.normalise_received(raw)
    assert received.value == datetime.fromisoformat(raw)      # what main stored
    assert received.value.tzinfo is None
    assert (received.submitted, received.had_offset) == (raw, False)
    # No zone is claimed for it in the evidence.
    assert received.evidence() == {
        "received_date_submitted": raw,
        "received_date_stored": datetime.fromisoformat(raw).isoformat(),
        "received_date_had_offset": False,
        "received_date_normalisation": "none_no_offset_submitted",
    }


@pytest.mark.parametrize("raw", [None, ""])
def test_no_value_is_no_value(raw):
    assert rt.normalise_received(raw) is None
    assert routes._parse_received(raw) is None
    assert rt.audit_fields(None, None) == {}


# ── a value with an offset: converted to UTC ─────────────────────────────────

@pytest.mark.parametrize("raw,stored", [
    # west of UTC, late evening: the next day in UTC
    ("2026-12-03T23:30:00-05:00", datetime(2026, 12, 4, 4, 30)),
    # east of UTC, after midnight: the previous day in UTC
    ("2026-12-04T02:00:00+05:30", datetime(2026, 12, 3, 20, 30)),
    ("2026-12-04T04:30:00Z", datetime(2026, 12, 4, 4, 30)),
    ("2026-12-04T04:30:00+00:00", datetime(2026, 12, 4, 4, 30)),
    ("2026-12-04T18:30:00+14:00", datetime(2026, 12, 4, 4, 30)),      # the bounds
    ("2026-12-03T16:30:00-12:00", datetime(2026, 12, 4, 4, 30)),
    ("2026-12-04T04:30:00.250000+00:00", datetime(2026, 12, 4, 4, 30, 0, 250000)),
])
def test_a_value_with_an_offset_is_stored_as_naive_utc(raw, stored):
    received = rt.normalise_received(raw)
    assert received.value == stored and received.value.tzinfo is None
    assert (received.submitted, received.had_offset) == (raw, True)
    assert received.evidence() == {
        "received_date_submitted": raw,
        "received_date_stored": stored.isoformat(),
        "received_date_had_offset": True,
        "received_date_normalisation": "converted_to_utc",
        "received_date_utc": stored.isoformat() + "+00:00",
    }


def test_the_same_instant_written_three_ways_is_one_stored_value_and_one_identity():
    forms = ["2026-12-04T04:30:00+00:00", "2026-12-03T23:30:00-05:00", "2026-12-04T04:30:00Z"]
    values = {rt.normalise_received(f).value for f in forms}
    assert values == {datetime(2026, 12, 4, 4, 30)}
    identities = {jobs.job_identity(sha256="a" * 64, delivery_label="December 2026",
                                    received_date=rt.normalise_received(f).value)
                  for f in forms}
    assert len(identities) == 1
    # ... and it is the identity of the stored value, so it can be recomputed from the row.
    assert identities == {jobs.job_identity(sha256="a" * 64, delivery_label="December 2026",
                                            received_date=datetime(2026, 12, 4, 4, 30))}


def test_the_calendar_day_is_the_utc_day_for_an_offset_value_and_unchanged_without_one():
    """The consequence of normalising, pinned so it is never a surprise."""
    def received_on(raw):
        return RceDeliveryJob(received_date=rt.normalise_received(raw).value).to_dict()["received_on"]

    assert received_on("2026-12-03T23:30:00-05:00") == "2026-12-04"   # a day later than written
    assert received_on("2026-12-04T02:00:00+05:30") == "2026-12-03"   # a day earlier than written
    assert received_on("2026-12-03T23:30:00") == "2026-12-03"         # no offset: as written
    assert received_on("2026-12-03") == "2026-12-03"
    west = jobs.job_identity(sha256="a" * 64, delivery_label="x",
                             received_date=rt.normalise_received("2026-12-03T23:30:00-05:00").value)
    naive = jobs.job_identity(sha256="a" * 64, delivery_label="x",
                              received_date=rt.normalise_received("2026-12-03T23:30:00").value)
    assert west != naive


# ── refusals ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw", [
    "yesterday", "2026-13-01", "2026-02-30", "09/01/2026", "2026-09-01T25:00:00",
    " 2026-09-01", "2026-09-01 ",                    # padded: refused before, refused now
    "2026-12-03T23:30:00+15:00",                     # offset beyond +14:00
    "2026-12-03T23:30:00-13:00",                     # offset beyond -12:00
    "2026-12-03T23:30:00+23:59",
    "2026-12-03T23:30:00+05:30:15",                  # offset not in whole minutes
    "0001-01-01T00:00:00+14:00",                     # cannot be expressed in UTC
    "9999-12-31T23:59:59-12:00",
    "2026-09-01" + "0" * 100,
])
def test_a_value_that_cannot_be_recorded_is_a_422(raw):
    with pytest.raises(rt.ReceivedDateRefused):
        rt.normalise_received(raw)
    with pytest.raises(HTTPException) as refused:
        routes._parse_received(raw)
    assert refused.value.status_code == 422
    assert refused.value.detail.startswith("received_date ")


def test_a_refused_value_is_quoted_back_bounded():
    with pytest.raises(HTTPException) as refused:
        routes._parse_received("x" * 50_000)
    assert len(refused.value.detail) < 140 and "x" * 41 not in refused.value.detail
    with pytest.raises(HTTPException) as short:
        routes._parse_received("09/01/2026")
    assert short.value.detail == ("received_date '09/01/2026' is not an ISO date "
                                  "(expected e.g. 2026-09-01).")     # main's message


def test_the_timestamp_is_normalised_before_the_bytes_are_preserved():
    # Order of the two calls in the route. The behavioural proof - a refused
    # value leaves no file, no job and no audit row - is the database-backed
    # test in tests/test_delivery_runner_events.py.
    source = inspect.getsource(routes.register_official_delivery)
    assert source.index("_parse_received(received_date)") < source.index("preserve_original(raw")


# ── the audit row and a reused job ───────────────────────────────────────────

def test_the_audit_fields_are_the_evidence_when_the_job_holds_this_request_s_value():
    received = rt.normalise_received("2026-12-03T23:30:00-05:00")
    assert rt.audit_fields(received, received.value) == received.evidence()
    naive = rt.normalise_received("2026-09-01")
    assert rt.audit_fields(naive, naive.value) == naive.evidence()


def test_a_request_handed_an_existing_job_does_not_claim_its_own_value_was_stored():
    """Identity is by DATE, so a second request with another time on the same day is
    handed the first job. The audit row reports what the job holds, and says they differ."""
    later = rt.normalise_received("2026-12-04T09:00:00+00:00")
    job_holds = datetime(2026, 12, 4, 4, 30)
    assert rt.audit_fields(later, job_holds) == {
        "received_date_submitted": "2026-12-04T09:00:00+00:00",
        "received_date_stored": "2026-12-04T04:30:00",
        "received_date_had_offset": True,
        "received_date_normalisation": "converted_to_utc",
        "received_date_differs_from_job": True,
        "received_date_this_request_normalised": "2026-12-04T09:00:00",
    }


# ── the job-side copy survives what happens to stage_detail ──────────────────

def test_the_evidence_is_displayed_unaltered_by_the_stage_detail_sanitizer():
    for raw in ("2026-12-03T23:30:00-05:00", "2026-12-04T04:30:00Z", "2026-09-01"):
        evidence = rt.normalise_received(raw).evidence()
        detail = {rt.STAGE_DETAIL_KEY: evidence, "PARSING": {"record_count": 3}}
        shown = sanitize_stored_error_tree(detail, strict_error_keys=True)
        assert shown[rt.STAGE_DETAIL_KEY] == evidence
        job = RceDeliveryJob(received_date=rt.normalise_received(raw).value, stage_detail=detail)
        assert job.to_dict()["stage_detail"][rt.STAGE_DETAIL_KEY] == evidence


# ── the deprecated synchronous route: evidence worded about the request ──────

@pytest.mark.parametrize("raw", ["2026-12-03T23:30:00-05:00", "2026-12-04T04:30:00Z", "2026-08-21"])
def test_request_evidence_says_normalised_never_stored(raw):
    received = rt.normalise_received(raw)
    stored_form, request_form = received.evidence(), rt.request_evidence(received)
    assert "received_date_stored" not in request_form
    assert request_form["received_date_normalised"] == stored_form["received_date_stored"]
    assert ({k: v for k, v in request_form.items() if k != "received_date_normalised"}
            == {k: v for k, v in stored_form.items() if k != "received_date_stored"})
    assert received.evidence() == stored_form            # the job-side evidence is not mutated


def test_the_synchronous_route_uses_the_same_function_and_refuses_before_ingest():
    import app.tefca_registry.rce.routes as sync_routes
    source = inspect.getsource(sync_routes._upload_delivery_body)
    assert "datetime.fromisoformat" not in source and "_datetime.fromisoformat" not in source
    assert source.index("receipt_time.normalise_received(received_date)") < source.index(
        "await ingest_delivery(")
