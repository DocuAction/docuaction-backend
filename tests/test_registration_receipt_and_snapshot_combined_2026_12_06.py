"""A receipt timestamp with an offset AND a snapshot date in one registration.

Two changes meet in `register_official_delivery`: the stated receipt timestamp
is normalised to UTC before it is stored (`receipt_time`), and a snapshot date
given at registration is checked against the receipt date and carried on the
job (`snapshot_date`). These tests cover the combination, which neither
change's own tests state:

  * there is ONE normalisation of the receipt timestamp, and the snapshot-date
    check is given the normalised (stored) value, so the request compares
    against the same calendar day the worker later reads from the column;
  * the job's `stage_detail` holds BOTH the receipt evidence and the
    registration snapshot carrier, written in the job's own INSERT;
  * the registration audit row holds both sets of fields;
  * a snapshot date after the normalised receipt date is refused before
    anything is preserved.

All dates are fixed and long past, so no result depends on the clock.
"""

from __future__ import annotations

import hashlib
import inspect
import uuid
from datetime import date, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.tefca_registry.rce import delivery_routes as routes
from app.tefca_registry.rce import receipt_time as rt
from app.tefca_registry.rce import snapshot_date as sd
from app.tefca_registry.rce.delivery_job_model import RceDeliveryJob
from rce_traceability_support import SYN, rolled_back_db  # noqa: F401

PM = SimpleNamespace(id=None, email="pm@test.local", role="program_manager")
BASIS = "synthetic transmittal naming the extract date"

#: (submitted receipt timestamp, what is stored, the stored value's calendar date)
EAST = ("2025-03-04T02:00:00+05:30", datetime(2025, 3, 3, 20, 30), date(2025, 3, 3))
WEST = ("2025-03-03T23:30:00-05:00", datetime(2025, 3, 4, 4, 30), date(2025, 3, 4))


# ── pure: the two helpers as the route chains them ──────────────────────────

def _check(received_date, snapshot):
    """Exactly what the route does with the two form values."""
    received = routes._parse_received(received_date)
    received_at = received.value if received else None
    return received, routes._parse_registration_snapshot(snapshot, BASIS, received_at, PM)


@pytest.mark.parametrize("submitted,stored,utc_day", [EAST, WEST])
def test_the_snapshot_check_uses_the_normalised_receipt_date(submitted, stored, utc_day):
    received, carrier = _check(submitted, utc_day.isoformat())
    assert received.value == stored and received.value.tzinfo is None
    assert carrier["snapshot_date"] == utc_day.isoformat()
    # The one calendar date both the request and the worker derive.
    assert sd.receipt_calendar_date(received.value) == utc_day


def test_a_snapshot_on_the_written_date_but_after_the_utc_date_is_refused():
    submitted, _, utc_day = EAST                     # written 03-04, UTC 03-03
    with pytest.raises(HTTPException) as refused:
        _check(submitted, "2025-03-04")
    assert refused.value.status_code == 422
    assert utc_day.isoformat() in refused.value.detail   # names the normalised date


def test_a_snapshot_on_the_utc_date_after_the_written_date_is_allowed():
    submitted, _, utc_day = WEST                     # written 03-03, UTC 03-04
    _, carrier = _check(submitted, "2025-03-04")
    assert carrier["snapshot_date"] == utc_day.isoformat() == "2025-03-04"


def test_the_route_normalises_once_and_checks_the_snapshot_with_that_value():
    source = inspect.getsource(routes.register_official_delivery)
    assert source.count("_parse_received(") == 1
    assert source.count("_parse_registration_snapshot(") == 1
    normalised = source.index("received_at = received.value if received else None")
    check = source.index("_parse_registration_snapshot(")
    preserve = source.index("preserve_original(raw")
    assert source.index("_parse_received(received_date)") < normalised < check < preserve
    call = source[check:source.index(")", check)]
    assert "received_at" in call and "received_date" not in call
    # No second conversion of the receipt timestamp in the route module.
    assert "fromisoformat(received_date" not in inspect.getsource(routes)


# ── database-backed: one registration carrying both ─────────────────────────

class _Upload:
    def __init__(self, raw, filename="synthetic-combined.csv"):
        self._raw, self.filename = raw, filename

    async def read(self):
        return self._raw


async def _register(db, monkeypatch, raw, *, received_date, snapshot_date, preserved=None):
    """The registration route's function with a rolled-back session. The upload
    scan and the file write are replaced; everything else is real."""
    from fastapi import Response

    import app.api.routes as api_routes
    from app.tefca_registry.rce import intake

    async def no_scan(*args, **kwargs):
        return None

    def no_write(raw_bytes, sha256, filename):
        if preserved is not None:
            preserved.append(sha256)
        return "(synthetic)"

    monkeypatch.setattr(api_routes, "_scan_upload_or_reject", no_scan)
    monkeypatch.setattr(intake, "preserve_original", no_write)
    request = SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))
    return await routes.register_official_delivery(
        request=request, response=Response(), file=_Upload(raw),
        delivery_period=f"{SYN}-COMBINED", source="ONC/RCE",
        received_date=received_date, government_reference=None, notes=None,
        delimiter="pipe", snapshot_date=snapshot_date, snapshot_date_basis=BASIS,
        db=db, user=PM)


async def _registered_audit_rows(db, job_id):
    from app.tefca_registry import models as reg
    rows = (await db.execute(
        select(reg.TefcaRegAuditLog)
        .where(reg.TefcaRegAuditLog.action == "rce_official_delivery_registered"))).scalars().all()
    return [r for r in rows if (r.metadata_ or {}).get("job_id") == str(job_id)]


def _bytes(tag):
    return f"id|name\r\n{uuid.uuid4()}|{SYN} combined {tag}\r\n".encode()


@pytest.mark.parametrize("submitted,stored,utc_day", [EAST, WEST])
async def test_one_registration_stores_the_utc_receipt_and_the_snapshot_date_together(
        rolled_back_db, monkeypatch, submitted, stored, utc_day):
    db = rolled_back_db
    raw = _bytes(submitted)
    preserved = []
    out = await _register(db, monkeypatch, raw, received_date=submitted,
                          snapshot_date=utc_day.isoformat(), preserved=preserved)
    job = await db.get(RceDeliveryJob, uuid.UUID(out["job"]["job_id"]))
    await db.refresh(job)

    # the receipt timestamp: stored as UTC, as #281's own test states it
    assert job.received_date == stored
    assert out["job"]["received_on"] == utc_day.isoformat()
    evidence = {
        "received_date_submitted": submitted,
        "received_date_stored": stored.isoformat(),
        "received_date_had_offset": True,
        "received_date_normalisation": "converted_to_utc",
        "received_date_utc": stored.isoformat() + "+00:00",
    }
    # ONE stage_detail, both keys, nothing else
    assert sorted(job.stage_detail) == sorted([rt.STAGE_DETAIL_KEY, sd.REGISTRATION_KEY])
    assert job.stage_detail[rt.STAGE_DETAIL_KEY] == evidence
    carrier = job.stage_detail[sd.REGISTRATION_KEY]
    assert (carrier["snapshot_date"], carrier["basis"]) == (utc_day.isoformat(), BASIS)
    assert carrier["recorded_by"] == "pm@test.local"
    assert out["job"]["stage_detail"][rt.STAGE_DETAIL_KEY] == evidence
    assert out["job"]["stage_detail"][sd.REGISTRATION_KEY] == carrier

    # ONE audit row, with both sets of fields beside the ones it always had
    (audit,) = await _registered_audit_rows(db, job.id)
    assert {k: v for k, v in audit.metadata_.items() if k.startswith("received_date")} == evidence
    assert audit.metadata_["snapshot_date"] == utc_day.isoformat()
    assert audit.metadata_["snapshot_date_basis"] == BASIS
    assert sorted(k for k in audit.metadata_
                  if not k.startswith(("received_date", "snapshot_date"))) == [
        "correlation_id", "delivery_period", "file_size_bytes", "government_reference",
        "job_id", "original_filename", "sha256", "source"]

    # ONE job: the same registration again is the same job, and the file has one job
    again = await _register(db, monkeypatch, raw, received_date=submitted,
                            snapshot_date=utc_day.isoformat(), preserved=preserved)
    assert again["job"]["job_id"] == out["job"]["job_id"]
    sha = hashlib.sha256(raw).hexdigest()
    jobs_for_file = (await db.execute(
        select(RceDeliveryJob).where(RceDeliveryJob.sha256 == sha))).scalars().all()
    assert [j.id for j in jobs_for_file] == [job.id]

    # the worker's own check on the stored value gives the request's answer
    assert sd.receipt_calendar_date(job.received_date) == utc_day
    assert sd.validate_snapshot_date(utc_day, BASIS, received=job.received_date) == BASIS


async def test_a_snapshot_after_the_normalised_receipt_date_leaves_no_trace(
        rolled_back_db, monkeypatch):
    db = rolled_back_db
    submitted, _, utc_day = EAST                     # written 03-04, UTC 03-03
    raw = _bytes("refused")
    preserved = []
    with pytest.raises(HTTPException) as refused:
        await _register(db, monkeypatch, raw, received_date=submitted,
                        snapshot_date="2025-03-04", preserved=preserved)
    assert refused.value.status_code == 422
    assert utc_day.isoformat() in refused.value.detail
    assert preserved == []
    sha = hashlib.sha256(raw).hexdigest()
    assert (await db.execute(
        select(RceDeliveryJob).where(RceDeliveryJob.sha256 == sha))).scalars().all() == []
