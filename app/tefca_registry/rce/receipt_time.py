"""The stated receipt timestamp of a delivery, normalised for storage (2026-12-06).

`rce_delivery_jobs.received_date` and `rce_source_intakes.received_at` are
`timestamp without time zone`.

  * A value submitted WITHOUT an offset is stored exactly as written. Its
    meaning is unchanged and it is not reinterpreted here: nothing in this
    module says which zone such a value is in.
  * A value submitted WITH an offset (or `Z`) is converted to UTC and stored as
    the naive UTC value. Before this, such a value reached the driver as an
    aware datetime and the job INSERT failed (asyncpg DataError) after the
    original bytes had already been preserved.

CONSEQUENCE, stated plainly: for an offset value, the stored CALENDAR DATE is
the UTC date of the instant, which can differ by one day from the date as
written (`2026-12-03T23:30:00-05:00` is stored as 2026-12-04 04:30). Everything
that reads the stored date sees the UTC day: job identity, `received_on`, the
"received" line of the processing report, the relationship supersession
boundary, and the snapshot-date "not after the receipt date" check.

The exact submitted string is never lost. Where it is kept depends on the route:

  * `POST /official-deliveries`: `evidence()` on the job row
    (`stage_detail[STAGE_DETAIL_KEY]`, in the job's own INSERT) and in the
    registration audit row.
  * `POST /deliveries` (deprecated, synchronous; no job row, and its only audit
    row is written before the body runs): `request_evidence()` on the intake
    row (`source_metadata[SOURCE_METADATA_KEY]`, in the intake's own INSERT).

Pure: no database, no clock.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

#: Offsets in civil use run from -12:00 to +14:00, in whole minutes. Anything
#: else is a typing error and is refused, not normalised into a
#: plausible-looking wrong instant.
MIN_OFFSET = timedelta(hours=-12)
MAX_OFFSET = timedelta(hours=14)
#: A refused value is quoted back at most this long (a full ISO instant with
#: microseconds and an offset is 32 characters).
ECHO_CHARS = 40
#: Longest input parsed at all.
MAX_INPUT_CHARS = 64

#: Key under which the evidence sits in `rce_delivery_jobs.stage_detail`,
#: written in the job's own INSERT.
STAGE_DETAIL_KEY = "RECEIPT_TIMESTAMP"

#: Key under which the synchronous route keeps `request_evidence()` in
#: `rce_source_intakes.source_metadata`.
SOURCE_METADATA_KEY = "receipt_timestamp"

SUBMITTED_KEY = "received_date_submitted"
STORED_KEY = "received_date_stored"
HAD_OFFSET_KEY = "received_date_had_offset"
NORMALISATION_KEY = "received_date_normalisation"
#: Present only when an offset was submitted: the stored value with `+00:00`.
UTC_KEY = "received_date_utc"
#: What the REQUEST's value normalises to (`request_evidence()`); a statement
#: about the request, not about any row.
NORMALISED_KEY = "received_date_normalised"

CONVERTED = "converted_to_utc"
NOT_CONVERTED = "none_no_offset_submitted"


class ReceivedDateRefused(ValueError):
    """The stated receipt timestamp cannot be recorded; the message says why."""


@dataclass(frozen=True)
class ReceivedDate:
    #: What is stored (naive).
    value: datetime
    #: Exactly what was submitted.
    submitted: str
    had_offset: bool

    def evidence(self) -> Dict[str, Any]:
        """What was submitted and what was stored. No zone is claimed for a
        value submitted without one."""
        out: Dict[str, Any] = {
            SUBMITTED_KEY: self.submitted,
            STORED_KEY: self.value.isoformat(),
            HAD_OFFSET_KEY: self.had_offset,
            NORMALISATION_KEY: CONVERTED if self.had_offset else NOT_CONVERTED,
        }
        if self.had_offset:
            out[UTC_KEY] = self.value.replace(tzinfo=timezone.utc).isoformat()
        return out


def request_evidence(received: "ReceivedDate") -> Dict[str, Any]:
    """`evidence()` worded as a fact about the REQUEST: `received_date_normalised`
    in place of `received_date_stored`.

    For a carrier that is written whether or not the value was stored. The
    synchronous route's intake is one: when the file's structure cannot be
    established, `ingest_delivery` records a FAILED intake carrying the caller's
    metadata but NOT the stated receipt date (its `received_at` is the ingest
    time). "Stored" would be false on that row; "normalised" is true on both.
    """
    out = received.evidence()
    out[NORMALISED_KEY] = out.pop(STORED_KEY)
    return out


def _refuse(text: str, why: str) -> ReceivedDateRefused:
    shown = text if len(text) <= ECHO_CHARS else text[:ECHO_CHARS] + "..."
    return ReceivedDateRefused(f"received_date {shown!r} {why}")


def normalise_received(raw: Optional[str]) -> Optional[ReceivedDate]:
    """None for no value; otherwise the value to store and what was submitted.

    Raises ReceivedDateRefused for a value that is not ISO, whose offset is
    outside -12:00..+14:00 or not in whole minutes, or that cannot be expressed
    in UTC. The value is parsed as submitted (not trimmed), as it always was.
    """
    if not raw:
        return None
    not_iso = "is not an ISO date (expected e.g. 2026-09-01)."
    if len(raw) > MAX_INPUT_CHARS:
        raise _refuse(raw, not_iso)
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        raise _refuse(raw, not_iso)
    if parsed.tzinfo is None:
        return ReceivedDate(value=parsed, submitted=raw, had_offset=False)
    offset = parsed.utcoffset()
    if (offset is None or offset < MIN_OFFSET or offset > MAX_OFFSET
            or offset % timedelta(minutes=1)):
        raise _refuse(raw, "has a UTC offset that is not between -12:00 and "
                           "+14:00 in whole minutes.")
    try:
        value = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    except (OverflowError, ValueError):
        raise _refuse(raw, "cannot be expressed in UTC.")
    return ReceivedDate(value=value, submitted=raw, had_offset=True)


def audit_fields(received: Optional[ReceivedDate], job_received_date) -> Dict[str, Any]:
    """What the registration audit row says about the receipt timestamp.

    Nothing when none was stated. `received_date_stored` is what the JOB holds,
    read back from the row: a registration that was handed an existing in-flight
    job (same bytes, label and receipt DATE) may have stated a different time of
    day, and the row is the truth about what is stored. When they differ the row
    says so, and carries what this request would have stored.
    """
    if received is None:
        return {}
    out = received.evidence()
    stored = job_received_date if isinstance(job_received_date, datetime) else None
    if stored is not None and stored != received.value:
        out[STORED_KEY] = stored.isoformat()
        out.pop(UTC_KEY, None)
        out["received_date_differs_from_job"] = True
        out["received_date_this_request_normalised"] = received.value.isoformat()
    return out
