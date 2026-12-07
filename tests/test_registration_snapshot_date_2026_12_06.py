"""The delivery's snapshot date may be given at registration (2026-12-06).

Before: the snapshot (population) date could only be recorded after a delivery
had been processed, so its first quality run never had it and a second run was
needed. Now `POST /official-deliveries` accepts an optional `snapshot_date` +
`snapshot_date_basis`; the worker records them on the intake through the one
existing writer before the quality stage.

No database is needed for anything in this file. The database-backed cases
(the route's 409, the worker's write, the first quality run seeing the date)
are in tests/test_delivery_runner_events.py, which CI's isolation-postgres job
runs.
"""
from __future__ import annotations

import asyncio
import types
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from app.tefca_registry.rce import delivery_routes as routes
from app.tefca_registry.rce import delivery_runner as runner
from app.tefca_registry.rce import models as m
from app.tefca_registry.rce import quality_engine as qe
from app.tefca_registry.rce import quality_rules as qr
from app.tefca_registry.rce import snapshot_date as sd

TODAY = datetime.now(timezone.utc).date()
BASIS = "ONC transmittal of 2026-12-03 names the extract date"
PM = types.SimpleNamespace(id=uuid.uuid4(), email="pm@test.local", role="program_manager")


# ── the one validator ────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw", ["2026-12-02", " 2026-12-02 ", "2024-02-29"])
def test_strict_iso_dates_are_accepted(raw):
    assert sd.parse_strict_iso_date(raw) == date.fromisoformat(raw.strip())


@pytest.mark.parametrize("raw", [
    "", None, "2026-12-2", "2026/12/02", "12-02-2026", "20261202", "2026-12-02T00:00:00",
    "2026-12-021", "2026-13-01", "2026-02-30", "December 2, 2026", "2026-12-02 00:00",
])
def test_anything_else_is_refused_and_never_truncated(raw):
    with pytest.raises(sd.SnapshotDateRefused):
        sd.parse_strict_iso_date(raw)


def test_the_validator_refuses_in_the_documented_order_and_returns_the_trimmed_basis():
    received = datetime(2026, 12, 3)
    today = date(2026, 12, 6)
    ok = sd.validate_snapshot_date(date(2026, 12, 2), f"  {BASIS}  ", received=received, today=today)
    assert ok == BASIS
    # same day as receipt, and no stated receipt date at all, are both fine
    sd.validate_snapshot_date(date(2026, 12, 3), BASIS, received=received, today=today)
    sd.validate_snapshot_date(date(2026, 12, 6), BASIS, received=None, today=today)
    with pytest.raises(sd.SnapshotDateRefused, match="basis of at least 10"):
        sd.validate_snapshot_date(date(2027, 1, 1), "too short", received=received, today=today)
    with pytest.raises(sd.SnapshotDateRefused, match="in the future"):
        sd.validate_snapshot_date(date(2026, 12, 7), BASIS, received=None, today=today)
    with pytest.raises(sd.SnapshotDateRefused, match="after the stated receipt"):
        sd.validate_snapshot_date(date(2026, 12, 4), BASIS, received=received, today=today)
    # no lower bound on any path: an old date with a basis is accepted
    sd.validate_snapshot_date(date(2019, 1, 1), BASIS, received=received, today=today)


# ── the one writer: unchanged for the operator route ─────────────────────────

class _Db:
    def __init__(self, intake=None, fail_commit=False):
        self.intake, self.added, self.commits, self.rollbacks = intake, [], 0, 0
        self.fail_commit = fail_commit

    async def get(self, model, key, **_options):
        return self.intake

    async def execute(self, statement, params=None):
        self.executed = getattr(self, "executed", []) + [(str(statement), params)]

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        if self.fail_commit:
            raise RuntimeError("database went away")
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1

    async def refresh(self, obj):
        self.refreshed = getattr(self, "refreshed", []) + [obj]


def _intake(received=datetime(2026, 12, 3), metadata=None):
    return types.SimpleNamespace(id=uuid.uuid4(), received_at=received,
                                 source_metadata=dict(metadata or {"registered_by": "pm@test.local"}))


def test_the_operator_route_s_write_is_exactly_what_it_was():
    db, intake = _Db(), _intake()
    result = sd.record_snapshot_date(db, intake, snapshot_date=date(2026, 12, 2), basis=BASIS,
                                     user=PM, ip_address="10.0.0.9")
    assert sorted(intake.source_metadata) == [
        "registered_by", "snapshot_date", "snapshot_date_basis",
        "snapshot_date_recorded_at", "snapshot_date_recorded_by"]
    assert sorted(result) == ["intake_id", "note", "previous_snapshot_date", "received_at",
                              "recorded_at", "recorded_by", "snapshot_date",
                              "snapshot_date_basis"]
    (row,) = db.added
    assert row.action == "source_snapshot_date_recorded" and row.ip_address == "10.0.0.9"
    assert row.actor_email == "pm@test.local" and row.actor_id == PM.id
    assert sorted(row.metadata_) == ["actor_role", "basis", "previous_snapshot_date",
                                     "received_at", "snapshot_date", "source_intake_id"]
    assert row.metadata_["previous_snapshot_date"] is None


@pytest.mark.parametrize("snapshot,basis,message", [
    (date(2026, 12, 2), "short", "basis of at least 10"),
    (TODAY + timedelta(days=1), BASIS, "in the future"),
    (date(2026, 12, 4), BASIS, "after the stated receipt"),
])
def test_the_writer_still_refuses_what_it_refused(snapshot, basis, message):
    db, intake = _Db(), _intake()
    before = dict(intake.source_metadata)
    with pytest.raises(sd.SnapshotDateRefused, match=message):
        sd.record_snapshot_date(db, intake, snapshot_date=snapshot, basis=basis, user=PM)
    assert intake.source_metadata == before and db.added == []


def test_a_later_operator_correction_is_not_labelled_as_registration():
    db, intake = _Db(), _intake()
    sd.record_snapshot_date(db, intake, snapshot_date=date(2026, 12, 2), basis=BASIS, user=PM,
                            recorded_via=sd.VIA_REGISTRATION, audit_extra={"job_id": "j"})
    assert intake.source_metadata["snapshot_date_recorded_via"] == "registration"
    sd.record_snapshot_date(db, intake, snapshot_date=date(2026, 12, 1), basis=BASIS, user=PM)
    assert "snapshot_date_recorded_via" not in intake.source_metadata
    assert db.added[1].metadata_["previous_snapshot_date"] == "2026-12-02"
    assert "recorded_via" not in db.added[1].metadata_


# ── the registration request ─────────────────────────────────────────────────

def test_no_snapshot_fields_means_nothing_to_carry():
    assert routes._parse_registration_snapshot(None, None, None, PM) is None
    assert routes._parse_registration_snapshot("", "  ", datetime(2026, 12, 3), PM) is None


def test_a_valid_date_and_basis_become_the_carrier():
    carrier = routes._parse_registration_snapshot(" 2026-12-02 ", f" {BASIS} ",
                                                  datetime(2026, 12, 3), PM)
    assert carrier["snapshot_date"] == "2026-12-02" and carrier["basis"] == BASIS
    assert carrier["recorded_by"] == "pm@test.local"
    assert carrier["actor_role"] == "program_manager"
    assert sorted(carrier) == ["actor_role", "basis", "recorded_at", "recorded_by",
                               "snapshot_date"]          # no user id is carried


@pytest.mark.parametrize("snapshot,basis,received", [
    ("2026-12-02", None, None),                               # date without a basis
    ("2026-12-02", "short", None),
    (None, BASIS, None),                                      # basis without a date
    ("2026-12-02T00:00:00", BASIS, None),                     # not a bare date
    ("02/12/2026", BASIS, None),
    ((TODAY + timedelta(days=1)).isoformat(), BASIS, None),   # future
    ("2026-12-04", BASIS, datetime(2026, 12, 3)),             # after the stated receipt date
])
def test_every_refusal_is_a_422(snapshot, basis, received):
    with pytest.raises(HTTPException) as refused:
        routes._parse_registration_snapshot(snapshot, basis, received, PM)
    assert refused.value.status_code == 422


def test_the_snapshot_is_validated_before_the_bytes_are_preserved():
    import inspect
    source = inspect.getsource(routes.register_official_delivery)
    assert source.index("_parse_registration_snapshot(") < source.index("preserve_original(raw")
    # the 409 for a differing in-flight registration precedes the events and the audit row
    assert (source.index("same_registration_snapshot(")
            < source.index("await _record_registration_events(")
            < source.index('await _audit(db, "rce_official_delivery_registered"'))


def test_same_date_and_basis_is_the_same_registration_whoever_and_whenever():
    a = sd.registration_carrier(snapshot_date=date(2026, 12, 2), basis=BASIS,
                                recorded_by="a@test.local", actor_role="program_manager")
    b = {**a, "recorded_by": "b@test.local", "recorded_at": "2026-12-06T01:02:03+00:00"}
    assert sd.same_registration_snapshot(a, b)
    assert sd.same_registration_snapshot(None, None) and sd.same_registration_snapshot({}, None)
    assert not sd.same_registration_snapshot(a, None)
    assert not sd.same_registration_snapshot(None, a)
    assert not sd.same_registration_snapshot(a, {**a, "snapshot_date": "2026-12-01"})
    assert not sd.same_registration_snapshot(a, {**a, "basis": BASIS + " (revised)"})


def test_an_ordinary_basis_sentence_is_displayed_unaltered():
    from app.core.logging_config import sanitize_stored_error_tree
    carrier = sd.registration_carrier(snapshot_date=date(2026, 12, 2), basis=BASIS,
                                      recorded_by="pm@test.local", actor_role="program_manager")
    shown = sanitize_stored_error_tree({sd.REGISTRATION_KEY: carrier}, strict_error_keys=True)
    assert shown[sd.REGISTRATION_KEY] == carrier


# ── the worker ───────────────────────────────────────────────────────────────

def _carrier(snapshot="2026-12-02", basis=BASIS):
    return {"snapshot_date": snapshot, "basis": basis, "recorded_by": "pm@test.local",
            "actor_role": "program_manager", "recorded_at": "2026-12-06T01:00:00+00:00"}


JOB = types.SimpleNamespace(id="job-1")


def _apply(db, carrier, job_id="job-1"):
    return asyncio.run(runner._apply_registration_snapshot(
        db, carrier, job=JOB, job_id=job_id, intake_id=uuid.uuid4(), actor="pm@test.local"))


def test_the_worker_records_the_date_through_the_one_writer_and_commits():
    intake = _intake()
    db = _Db(intake)
    assert _apply(db, _carrier()) == {"applied": True, "snapshot_date": "2026-12-02"}
    meta = intake.source_metadata
    assert meta["snapshot_date"] == "2026-12-02" and meta["snapshot_date_basis"] == BASIS
    assert meta["snapshot_date_recorded_by"] == "pm@test.local"
    assert meta["snapshot_date_recorded_at"] and meta["snapshot_date_recorded_via"] == "registration"
    assert db.commits == 1
    (row,) = db.added
    assert row.action == "source_snapshot_date_recorded"
    assert row.actor_email == "pm@test.local" and row.ip_address is None
    assert row.metadata_["recorded_via"] == "registration"
    assert row.metadata_["executor"] == "delivery_worker" and row.metadata_["job_id"] == "job-1"
    assert row.metadata_["actor_role"] == "program_manager"
    assert row.metadata_["stated_at_registration"] == "2026-12-06T01:00:00+00:00"
    # what the FMT-003 version gate requires of an audited snapshot date
    assert qe.snapshot_date_is_audited(intake) is True
    assert qe.snapshot_date_from_metadata(intake) == date(2026, 12, 2)


@pytest.mark.parametrize("carrier,reason", [
    (_carrier(snapshot="2026-12-04"), "refused"),              # after the receipt date
    (_carrier(snapshot="not-a-date"), "refused"),
    (_carrier(basis="short"), "refused"),
])
def test_a_refusal_at_ingest_never_fails_the_job_and_writes_nothing(carrier, reason):
    intake = _intake()
    before = dict(intake.source_metadata)
    db = _Db(intake)
    result = _apply(db, carrier)
    assert result["applied"] is False and result["reason"] == reason
    assert intake.source_metadata == before and db.added == [] and db.commits == 0
    assert db.rollbacks == 1 and db.refreshed == [JOB]   # the rollback expired the job


def test_any_other_failure_is_settled_and_reported_never_raised():
    db = _Db(_intake(), fail_commit=True)
    assert _apply(db, _carrier()) == {"applied": False, "reason": "RuntimeError"}
    assert db.rollbacks == 1 and db.refreshed == [JOB]


def test_an_intake_that_already_has_a_snapshot_date_is_left_alone():
    intake = _intake(metadata={"snapshot_date": "2026-11-30", "snapshot_date_basis": BASIS,
                               "snapshot_date_recorded_by": "other@test.local"})
    before = dict(intake.source_metadata)
    db = _Db(intake)
    assert _apply(db, _carrier()) == {"applied": False,
                                      "reason": "snapshot_date_already_recorded"}
    assert intake.source_metadata == before and db.added == [] and db.commits == 0


def test_registration_without_a_date_leaves_the_registration_metadata_as_it_was():
    # That the runner makes no call without a date, and makes it between Area 1
    # and the quality stage with one, is proved by running `_run_stages` against
    # PostgreSQL in tests/test_delivery_runner_events.py, not by reading source.
    job = types.SimpleNamespace(id=uuid.uuid4(), registered_by="pm@test.local",
                                government_reference=None, notes=None, source_name="ONC/RCE")
    assert sorted(runner._registration_metadata(job)) == [
        "declared_source", "government_reference", "official_onc_rce_delivery",
        "registered_by", "registration_job_id", "registration_notes"]


# ── what an earlier snapshot date changes in the first quality run ───────────

class _Result:
    def __init__(self, scalar=None, rows=()):
        self._scalar, self._rows = scalar, list(rows)

    def scalar(self):
        return self._scalar

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)


class _Session:
    def __init__(self, intake, records):
        self.intake, self.records, self.issue_rows, self.added = intake, records, [], []

    async def get(self, model, key, **_options):
        return self.intake

    def add(self, obj):
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        self.added.append(obj)

    async def flush(self):
        return None

    async def execute(self, statement, params=None):
        if isinstance(params, list):
            self.issue_rows.extend(params)
            return _Result()
        if "count(" in str(statement).lower():
            return _Result(scalar=len(self.records))
        return _Result(rows=self.records)

    async def commit(self):
        return None


RECORDS = [
    {"sequoiaorgtype": "Participant", "name": "No NPI, treatment", "purposesofuse": "T-TRTMNT",
     "NPI": "", "address_postalCode": "20152", "address_state": "VA"},
    {"sequoiaorgtype": "Participant", "name": "No NPI, payment", "purposesofuse": "T-PYMNT",
     "NPI": "", "address_postalCode": "22030", "address_state": "VA"},
    {"sequoiaorgtype": "Subparticipant", "name": "Has NPI", "purposesofuse": "T-TRTMNT",
     "NPI": "1234567893", "address_postalCode": "20001", "address_state": "DC"},
    {"sequoiaorgtype": "Participant", "name": "No NPI, treat", "purposesofuse": "T-TREAT",
     "NPI": "", "address_postalCode": "02101", "address_state": "MA"},
]


def _quality_run(metadata, monkeypatch, effective=None):
    async def no_cross_record_facts(db, intake_id):
        return {}
    monkeypatch.setattr(qe, "_build_dataset_context", no_cross_record_facts)
    monkeypatch.setattr(qr, "FMT_003_V1_1_EFFECTIVE", effective)
    monkeypatch.delenv(qe.PROPOSED_ASSESSMENT_AS_OF_ENV, raising=False)
    intake = types.SimpleNamespace(id=uuid.uuid4(), headers=list(RECORDS[0]),
                                   source_metadata=dict(metadata), duplicate_of_intake_id=None)
    records = [types.SimpleNamespace(id=uuid.uuid4(), line_number=i + 2, parse_status="ok",
                                     field_count=len(v), parsed=dict(v))
               for i, v in enumerate(RECORDS)]
    db = _Session(intake, records)
    asyncio.run(qe.run_quality_engine(db, intake.id, executed_by="test"))
    line_of = {r.id: r.line_number for r in records}
    run = next(o for o in db.added if isinstance(o, m.RceIngestionRun))
    return run, sorted((line_of.get(i["source_record_id"], 0), i["rule_id"], i["rule_version"],
                        i["issue_type"], i["severity"], i["correction_authority"],
                        i["field_name"] or "", i["original_value"] or "", i["description"])
                       for i in db.issue_rows)


def _as_registered_with_a_date(snapshot="2026-12-02"):
    intake = _intake(received=datetime(2026, 12, 3), metadata={"registered_by": "pm@test.local"})
    _apply(_Db(intake), _carrier(snapshot=snapshot))
    return intake.source_metadata


def test_a_date_at_registration_changes_only_npi_001_s_description_text(monkeypatch):
    """Ruling on the side effect: NPI-001 reads the snapshot date for its deadline
    assessment, so a delivery registered WITH a date differs from one registered
    without, on its first run, in the TEXT of NPI-001 findings and in nothing
    else: same findings, same rule versions, types, severities, authorities,
    fields and values, for every rule."""
    _, without = _quality_run({"registered_by": "pm@test.local"}, monkeypatch)
    _, with_date = _quality_run(_as_registered_with_a_date(), monkeypatch)
    assert [i[:8] for i in with_date] == [i[:8] for i in without]
    differing = {i[1] for i, j in zip(with_date, without) if i[8] != j[8]}
    assert differing == {"NPI-001"}
    npi_001 = [i for i in with_date if i[1] == "NPI-001"]
    assert npi_001 and all("snapshot=2026-12-02" in i[8] for i in npi_001)
    assert all("snapshot=missing" in i[8] for i in without if i[1] == "NPI-001")


def test_the_first_quality_run_of_a_delivery_registered_with_a_date_has_its_period(monkeypatch):
    """The point of the change: with an effective date in force (set here only),
    the FIRST run resolves by the delivery's period; without a date it stays
    historical and says why."""
    effective = date(2026, 12, 1)
    run, _ = _quality_run(_as_registered_with_a_date("2026-12-02"), monkeypatch, effective)
    assert run.assessment_metadata["fmt_003"]["version"] == "1.1.0"
    run, _ = _quality_run(_as_registered_with_a_date("2026-11-03"), monkeypatch, effective)
    assert (run.assessment_metadata["fmt_003"]["version"],
            run.assessment_metadata["fmt_003"]["reason"]) == (
        "1.0.0", "snapshot_date_before_effective_date")
    run, _ = _quality_run({"registered_by": "pm@test.local"}, monkeypatch, effective)
    assert (run.assessment_metadata["fmt_003"]["version"],
            run.assessment_metadata["fmt_003"]["reason"]) == ("1.0.0", "snapshot_date_absent")


def test_the_effective_date_is_still_unset():
    assert qr.FMT_003_V1_1_EFFECTIVE is None


# ── limits that do not depend on the form layer (review finding 7) ───────────

def test_the_basis_limit_is_enforced_by_the_validator_itself():
    received, today = datetime(2026, 12, 3), date(2026, 12, 6)
    at_limit = "b" * sd.MAX_BASIS_CHARS
    assert sd.MAX_BASIS_CHARS == 2000
    assert sd.validate_snapshot_date(date(2026, 12, 2), at_limit, received=received,
                                     today=today) == at_limit
    # surrounding whitespace is trimmed before the length is measured
    assert sd.validate_snapshot_date(date(2026, 12, 2), f"  {at_limit}  ", received=received,
                                     today=today) == at_limit
    with pytest.raises(sd.SnapshotDateRefused, match="longer than 2000"):
        sd.validate_snapshot_date(date(2026, 12, 2), at_limit + "b", received=received,
                                  today=today)
    # every path: the writer, the registration request and the worker
    db, intake = _Db(), _intake()
    with pytest.raises(sd.SnapshotDateRefused, match="longer than 2000"):
        sd.record_snapshot_date(db, intake, snapshot_date=date(2026, 12, 2),
                                basis=at_limit + "b", user=PM)
    assert db.added == []
    with pytest.raises(HTTPException) as refused:
        routes._parse_registration_snapshot("2026-12-02", at_limit + "b",
                                            datetime(2026, 12, 3), PM)
    assert refused.value.status_code == 422 and len(refused.value.detail) < 100
    assert _apply(_Db(_intake()), _carrier(basis=at_limit + "b"))["reason"] == "refused"


def test_a_refused_date_is_quoted_back_bounded():
    huge = "9" * 50_000
    with pytest.raises(sd.SnapshotDateRefused) as refused:
        sd.parse_strict_iso_date(huge)
    assert len(str(refused.value)) < 100 and "9" * 21 not in str(refused.value)
    with pytest.raises(HTTPException) as http:
        routes._parse_registration_snapshot(huge, BASIS, None, PM)
    assert http.value.status_code == 422 and len(http.value.detail) < 100
    # a short wrong value is still quoted in full, so the operator sees what was wrong
    with pytest.raises(sd.SnapshotDateRefused, match="'02/12/2026'"):
        sd.parse_strict_iso_date("02/12/2026")
    # the worker's stored refusal text is bounded too
    result = _apply(_Db(_intake()), _carrier(snapshot=huge))
    assert result["reason"] == "refused" and len(result["refusal"]) < 100


# ── one calendar date for the receipt timestamp (review finding 10) ──────────

def test_a_naive_receipt_timestamp_is_its_own_date_as_before():
    assert sd.receipt_calendar_date(None) is None
    assert sd.receipt_calendar_date(datetime(2026, 12, 3, 23, 59)) == date(2026, 12, 3)
    assert sd.receipt_calendar_date(datetime(2026, 12, 3)) == date(2026, 12, 3)


@pytest.mark.parametrize("submitted,utc_day", [
    ("2026-12-03T23:30:00-05:00", date(2026, 12, 4)),   # evening in -05:00, next day in UTC
    ("2026-12-04T00:30:00+05:00", date(2026, 12, 3)),   # after midnight in +05:00, previous day in UTC
    ("2026-12-03T12:00:00+00:00", date(2026, 12, 3)),
])
def test_the_request_and_the_worker_agree_across_midnight(submitted, utc_day):
    """The request may hold the receipt timestamp with the offset as submitted; the worker
    holds the stored form (naive, UTC). Both must put the receipt on the same calendar day,
    so a date the request accepts is never refused at ingest for this reason."""
    as_submitted = datetime.fromisoformat(submitted)
    as_stored = as_submitted.astimezone(timezone.utc).replace(tzinfo=None)
    assert sd.receipt_calendar_date(as_submitted) == utc_day
    assert sd.receipt_calendar_date(as_stored) == utc_day
    today = date(2026, 12, 20)
    for received in (as_submitted, as_stored):
        sd.validate_snapshot_date(utc_day, BASIS, received=received, today=today)
        with pytest.raises(sd.SnapshotDateRefused, match="after the stated receipt") as refused:
            sd.validate_snapshot_date(utc_day + timedelta(days=1), BASIS, received=received,
                                      today=today)
        assert utc_day.isoformat() in str(refused.value)
    # the request and the worker, end to end on the two forms
    carrier = routes._parse_registration_snapshot(utc_day.isoformat(), BASIS, as_submitted, PM)
    assert _apply(_Db(_intake(received=as_stored)), carrier)["applied"] is True
    with pytest.raises(HTTPException) as http:
        routes._parse_registration_snapshot((utc_day + timedelta(days=1)).isoformat(), BASIS,
                                            as_submitted, PM)
    assert http.value.status_code == 422
