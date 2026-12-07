"""Authoritative population (snapshot) date of a delivery — recorded, never inferred.

A delivery carries three kinds of time that must not be confused:

* `received_at`  — the registrant-stated RECEIPT date (`received_date` on the registration form);
* `created_at`   — when DocuAction ingested the file;
* snapshot date  — the population date the publisher's extract represents (e.g. the RCE directory
                   as of 2026-09-02).

Nothing in the delivery file or its receipt proves the third, so it is recorded here by an
authorised operator **with its basis** (what document or communication establishes it) and an
audit row, into `rce_source_intakes.source_metadata["snapshot_date"]`. The quality engine reads
only that key (`quality_engine.snapshot_date_from_metadata`); when it is absent the deadline
assessment of NPI-001 1.4.0 stays `unresolved`. A file-name pattern such as
`onc-snapshot-20260902.csv` is evidence an operator may cite in the basis; it is never read
automatically.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Any, Dict, Optional

from app.tefca_registry import audit as reg_audit

SNAPSHOT_DATE_KEY = "snapshot_date"
BASIS_KEY = "snapshot_date_basis"
RECORDED_BY_KEY = "snapshot_date_recorded_by"
RECORDED_AT_KEY = "snapshot_date_recorded_at"
AUDIT_ACTION = "source_snapshot_date_recorded"
MIN_BASIS_CHARS = 10
#: Enforced HERE, not only by a form field: the limit must hold for any caller.
#: It is the limit both routes already declare on their form fields.
MAX_BASIS_CHARS = 2000
#: A refused date is quoted back at most this long (an ISO date is 10).
_ECHO_CHARS = 20

#: How the date reached the intake, written ONLY when the caller says so: the
#: registration path says "registration"; the operator route says nothing, so
#: what it writes is what it always wrote.
RECORDED_VIA_KEY = "snapshot_date_recorded_via"
VIA_REGISTRATION = "registration"

#: Where a snapshot date given AT REGISTRATION waits between the request and
#: the worker: `rce_delivery_jobs.stage_detail[REGISTRATION_KEY]`, written in the
#: job's own INSERT. It is operator-entered provenance, not a stage observation;
#: it sits here because no column exists for it and the change was to need no
#: migration (recorded as debt: a real column in a later migration window).
REGISTRATION_KEY = "REGISTRATION_SNAPSHOT_DATE"
#: Stage-detail key under which the worker reports what it did with it.
APPLIED_KEY = "SNAPSHOT_DATE_AT_REGISTRATION"

_ISO_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


#: Every key `record_snapshot_date` may write. Migration
#: 20261207_intake_snapshot_writer lets the runtime role change exactly these keys
#: of `source_metadata` and nothing else (pinned by a test).
WRITABLE_KEYS = (SNAPSHOT_DATE_KEY, BASIS_KEY, RECORDED_BY_KEY, RECORDED_AT_KEY, RECORDED_VIA_KEY)


class SnapshotDateRefused(ValueError):
    """The request does not establish an auditable snapshot date."""


#: Written to `area1.justification` (transaction-local) before a snapshot-date
#: write, so the row `trg_area1_intake_mutation` adds to area1_mutation_log says
#: why an immutable-table row changed instead of carrying no justification.
JUSTIFICATION = ("snapshot_date recorded via {via}: only the snapshot-date keys of "
                 "source_metadata change; see the source_snapshot_date_recorded audit row")


async def lock_intake(db, intake_id, *, via: str):
    """The intake row, locked FOR UPDATE until the caller's transaction ends, and
    reloaded from the database (not a stale identity-map copy).

    Both writers (the operator route and the registration path in the worker)
    take this lock before reading the existing snapshot date, so the
    "already recorded?" check, the write and the audit row's previous value all
    see the same, current row: two writers serialize instead of overwriting
    each other."""
    from sqlalchemy import text

    from app.tefca_registry.rce import models as m

    intake = await db.get(m.RceSourceIntake, intake_id, with_for_update=True,
                          populate_existing=True)
    if intake is not None:
        await db.execute(text("SELECT set_config('area1.justification', :j, true)"),
                         {"j": JUSTIFICATION.format(via=via)})
    return intake


def parse_strict_iso_date(raw: Any) -> date:
    """`YYYY-MM-DD` exactly, or SnapshotDateRefused. No time part, no truncation: a value
    such as `2026-12-02T00:00:00` or `2026-12-021` is refused, never cut down to a date."""
    text = str(raw or "").strip()
    shown = text if len(text) <= _ECHO_CHARS else text[:_ECHO_CHARS] + "..."
    if not _ISO_DATE.match(text):
        raise SnapshotDateRefused(f"snapshot_date {shown!r} is not an ISO date (YYYY-MM-DD)")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise SnapshotDateRefused(f"snapshot_date {shown!r} is not a calendar date (YYYY-MM-DD)")


def receipt_calendar_date(received: Optional[datetime]) -> Optional[date]:
    """THE calendar date of a receipt timestamp, for every snapshot-date check.

    A naive timestamp is this codebase's stored form (UTC by construction): its own date.
    A timestamp carrying an offset is converted to UTC first, so the request (which may hold
    the value as submitted) and the worker (which holds what was stored) cannot land on
    different days for the same instant.
    """
    if received is None:
        return None
    if received.tzinfo is not None:
        received = received.astimezone(timezone.utc)
    return received.date()


def validate_snapshot_date(snapshot_date: date, basis: Optional[str], *,
                           received: Optional[datetime], today: Optional[date] = None) -> str:
    """THE checks a snapshot date must pass, for every path that records one. Pure.

    Returns the trimmed basis. Refuses (SnapshotDateRefused), in this order: a basis shorter
    than MIN_BASIS_CHARS or longer than MAX_BASIS_CHARS; a date in the future (UTC); a date
    after the stated receipt date (a population cannot be extracted after it was received;
    the receipt's calendar date is `receipt_calendar_date`). No lower bound is applied on
    any path: none has a recorded basis, and a bound on one path only would let the two
    paths accept different dates for the same field.
    """
    basis = (basis or "").strip()
    if len(basis) < MIN_BASIS_CHARS:
        raise SnapshotDateRefused(f"a basis of at least {MIN_BASIS_CHARS} characters is required "
                                  "(what document or communication establishes the snapshot date)")
    if len(basis) > MAX_BASIS_CHARS:
        raise SnapshotDateRefused(f"the basis is longer than {MAX_BASIS_CHARS} characters")
    today = today or datetime.now(timezone.utc).date()
    if snapshot_date > today:
        raise SnapshotDateRefused(f"snapshot date {snapshot_date.isoformat()} is in the future")
    received_on = receipt_calendar_date(received)
    if received_on is not None and snapshot_date > received_on:
        raise SnapshotDateRefused(f"snapshot date {snapshot_date.isoformat()} is after the stated receipt "
                                  f"date {received_on.isoformat()}; a population cannot be extracted after "
                                  "it was received")
    return basis


def registration_carrier(*, snapshot_date: date, basis: str, recorded_by: Optional[str],
                         actor_role: Optional[str]) -> Dict[str, Any]:
    """What the registration request leaves on the job for the worker. Already validated."""
    return {"snapshot_date": snapshot_date.isoformat(), "basis": basis,
            "recorded_by": recorded_by, "actor_role": actor_role,
            "recorded_at": datetime.now(timezone.utc).isoformat()}


def same_registration_snapshot(a: Optional[Dict[str, Any]], b: Optional[Dict[str, Any]]) -> bool:
    """Do two registrations state the same snapshot date and basis (or both none)? Who and
    when are NOT compared: a second click with the same values is the same registration."""
    def key(value):
        return (value.get("snapshot_date"), value.get("basis")) if value else None
    return key(a) == key(b)


def record_snapshot_date(db, intake, *, snapshot_date: date, basis: str, user,
                         ip_address: str | None = None,
                         recorded_via: Optional[str] = None,
                         audit_extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Record (or re-record, append-only in the audit log) the delivery's snapshot date.

    Refuses a future date, a date after the stated receipt date (a population cannot be
    extracted after it was received), and a basis shorter than MIN_BASIS_CHARS. Never changes
    `received_at`. The previous value, if any, is kept in the audit row.

    THE ONLY WRITER of the four snapshot keys. `recorded_via` and `audit_extra` are for the
    registration path (the worker applying a date the registrant gave); when they are not
    given, the metadata and the audit row are exactly what they were before they existed.
    """
    received = getattr(intake, "received_at", None)
    basis = validate_snapshot_date(snapshot_date, basis, received=received)
    actor_id, actor_email = reg_audit.actor_of(user)
    meta = dict(intake.source_metadata or {})
    previous = meta.get(SNAPSHOT_DATE_KEY)
    now = datetime.now(timezone.utc).isoformat()
    meta.update({SNAPSHOT_DATE_KEY: snapshot_date.isoformat(), BASIS_KEY: basis,
                 RECORDED_BY_KEY: actor_email or str(actor_id or "unknown"), RECORDED_AT_KEY: now})
    if recorded_via:
        meta[RECORDED_VIA_KEY] = recorded_via
    else:
        meta.pop(RECORDED_VIA_KEY, None)   # a later operator correction is not "via registration"
    intake.source_metadata = meta   # new dict: SQLAlchemy sees the JSONB change
    audit_metadata = {"source_intake_id": str(intake.id), "snapshot_date": snapshot_date.isoformat(),
                      "previous_snapshot_date": previous, "basis": basis,
                      "received_at": received.isoformat() if received else None,
                      "actor_role": getattr(user, "role", None)}
    if recorded_via:
        audit_metadata["recorded_via"] = recorded_via
    if audit_extra:
        audit_metadata.update(audit_extra)
    reg_audit.record(db, AUDIT_ACTION, None, actor_id=actor_id, actor_email=actor_email,
                     ip_address=ip_address, metadata=audit_metadata)
    return {"intake_id": str(intake.id), SNAPSHOT_DATE_KEY: snapshot_date.isoformat(), BASIS_KEY: basis,
            "previous_snapshot_date": previous, "received_at": received.isoformat() if received else None,
            "recorded_by": meta[RECORDED_BY_KEY], "recorded_at": now,
            "note": "received_at is the stated receipt date and is unchanged; the quality engine reads "
                    "snapshot_date only from this metadata; assessments already issued are not re-run."}
