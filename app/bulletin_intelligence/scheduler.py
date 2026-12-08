"""
DocuAction Bulletin Intelligence — Daily Delivery Scheduler (self-healing)

Schedule (all times America/New_York):
  Sunday 8 PM ET   → Preview run (generate, hold for review — no auto-send)
  Monday 1 AM ET   → Weekend rollup delivery (Fri+Sat+Sun, 72h) + deliver
  Tue–Sat 1 AM ET  → Daily 24h briefing + deliver

Why 1 AM (was 6 AM): gives a large buffer before the team needs the bulletin,
so a slow run, a retry, or a self-heal catch-up still lands well before anyone is
waiting on it in the morning.

Self-healing design — three independent safety nets so a morning is never
silently dropped (the failure mode we hit when a restart near run-time made
APScheduler skip the whole day):

  1. misfire_grace_time + coalesce on every job — if the scheduler is alive but
     the job fires late (busy loop, brief pause), it still runs instead of being
     skipped by APScheduler's 1-second default grace.

  2. Catch-up watchdog (hourly + on startup) — independent of APScheduler's
     timing. It asks "is today a delivery day, is it past run-time, and is there
     NO briefing for today yet?" If so, it runs the cycle now. This recovers the
     case APScheduler cannot: a process that started AFTER the scheduled time
     (Railway redeploy at 4:30 AM) never fires today's cron, but the watchdog
     does. Once today's briefing exists, the watchdog is a no-op.

  3. Retry + alert — every cycle runs through _run_cycle_with_retry: up to 3
     attempts, and if it still fails (or comes back empty) an alert email goes
     to ALERT_EMAIL so a human knows immediately. Alerts are de-duped to at most
     one per day per reason so a persistent failure doesn't spam the inbox.
"""
import os
import hashlib
import logging
import asyncio
from datetime import datetime, timedelta, timezone

import httpx

try:
    from zoneinfo import ZoneInfo  # Python 3.9+ stdlib, no pytz dependency
    ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover — fallback if tzdata missing
    try:
        import pytz
        ET = pytz.timezone("America/New_York")
    except Exception:
        from datetime import timezone as _tz
        ET = _tz.utc  # last-resort: UTC (scheduler still runs, time approximate)

logger = logging.getLogger(__name__)
_scheduler = None
_startup_task = None   # keeps a strong ref to the boot catch-up task (avoids GC)

# ── Tunables ────────────────────────────────────────────────────────────────
RUN_HOUR = 0                       # 12 AM ET (delivery fires at RUN_HOUR:RUN_MINUTE)
RUN_MINUTE = 1                     # :01 → 12:01 AM ET daily delivery
PREVIEW_HOUR = 20                  # Sunday 8 PM ET preview
MAX_CYCLE_ATTEMPTS = 3             # retries per cycle before alerting
RETRY_BACKOFF_S = 90               # wait between cycle retries
# Waits of RETRY_BACKOFF_S for a non-e-mailing cycle that holds the engine's
# guard. Together they must exceed engine.CYCLE_LOCK_TTL.
MAX_GUARD_WAITS = 3
MIN_VALID_ARTICLES = 1             # a real briefing must carry at least this many
# A late job is still worth running any time before the team needs it. 5 hours
# means a job scheduled for 1 AM still fires up to 6 AM if the scheduler was busy.
MISFIRE_GRACE_S = 5 * 3600
ALERT_EMAIL = os.getenv("BULLETIN_ALERT_EMAIL", "imran@agtbi.com")
ALERT_FROM = os.getenv("BULLETIN_ALERT_FROM", "intelligence@docuaction.io")

# De-dupe alerts: at most one email per (date, reason) so a stuck day doesn't spam.
_alerted = set()


# ── One delivery per agency per Eastern date (2026-12-06) ────────────────────
# Everything that asks "which day is this delivery for?" or "has today's been
# done?" goes through the helpers below. The day is always the America/New_York
# date. The container's own clock is not used: on a UTC container the local date
# is already tomorrow from 19:00/20:00 ET, and the old check, which compared a
# local-date prefix, then found no briefing for "today" every evening.

def et_date(value):
    """The Eastern date of an instant, or None if `value` is not a time.

    Accepts an aware datetime, a naive one (taken as UTC, which is how the
    engine stamps `generated_at`), or an ISO-8601 string.
    """
    if value is None or value == "":
        return None
    if not hasattr(value, "astimezone"):
        try:
            value = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(ET).date()


def et_day_bounds_utc(day):
    """[start, end) of an Eastern calendar day, in UTC. 23 or 25 hours long on
    the two days the clocks change."""
    start = datetime(day.year, day.month, day.day, tzinfo=ET)
    nxt = day + timedelta(days=1)
    end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=ET)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


def single_run_key(kind: str, agency_id: str, day) -> int:
    """Advisory-lock key for one kind of scheduled run, agency and Eastern date.
    A signed 64-bit integer, as PostgreSQL's advisory locks take."""
    name = f"bulletin-scheduler:{kind}:{agency_id}:{day.isoformat()}"
    return int.from_bytes(hashlib.sha256(name.encode("utf-8")).digest()[:8],
                          "big", signed=True)


async def _try_lock(key: int):
    """The connection holding the lock, or None if another instance holds it.
    Raises when the database cannot be asked."""
    from app.bulletin_intelligence import bulletin_store
    return await bulletin_store.acquire_run_lock(key)


async def _unlock(conn, key: int) -> None:
    if conn is None:
        return
    try:
        from app.bulletin_intelligence import bulletin_store
        await bulletin_store.release_run_lock(conn, key)
    except Exception as e:  # never let a release problem fail a finished run
        logger.warning(f"single-run lock release failed: {e}")


async def _scheduled_delivery_done(agency_id: str, day, *, include_briefings: bool) -> bool:
    """Whether today's scheduled delivery has already been dealt with, read from
    the database. Raises when the database cannot be asked.

    A claim row for the date means a scheduler has already reached the send,
    whatever came of it (a failed or unconfirmed send is not repeated
    automatically). For the catch-up, a stored briefing generated on that
    Eastern date also counts, as it always did; that also covers a delivery made
    earlier in the day by an image that predates the claim.
    """
    from app.bulletin_intelligence import bulletin_store
    if await bulletin_store.scheduled_delivery_claim(agency_id, day.isoformat()):
        return True
    if include_briefings:
        start, end = et_day_bounds_utc(day)
        return await bulletin_store.briefing_generated_between(agency_id, start, end)
    return False


async def _run_scheduled(agency_id: str, *, label: str, auto_deliver: bool,
                         lookback_hours: int, catch_up: bool = False,
                         day=None) -> dict:
    """Run one scheduled cycle, at most once across every process.

    Two layers, both in the database:
      1. an advisory lock for (kind, agency, Eastern date), held for the whole
         run including retries, so a second scheduler does not also generate;
      2. inside the cycle, a delivery claim, so at most one e-mail goes out.

    WHEN THE DATABASE CANNOT BE ASKED (lock or read fails). This is a business
    choice, recorded here so it is not rediscovered by accident:
      * a scheduled fire (00:01 ET, Sunday preview) FAILS OPEN: it runs and
        sends as it did before these guards existed, and alerts. A fault in the
        guard must not cost the morning bulletin.
      * the catch-up (start-up and hourly watchdog) FAILS CLOSED: it does
        nothing and alerts. It exists to repair a missed delivery, and without
        the database it cannot know whether one was missed.
    """
    kind = "delivery" if auto_deliver else "preview"
    # `day` is the Eastern date the caller planned for (the catch-up passes the
    # date its label and lookback were chosen for); otherwise it is read now.
    today = day if day is not None else et_date(datetime.now(ET))
    key = single_run_key(kind, agency_id, today)
    conn = None
    try:
        conn = await _try_lock(key)
        if conn is None:
            logger.info(f"{label}: another instance is running {kind} for {agency_id} "
                        f"({today}) - leaving it")
            return {"agency_id": agency_id, "status": "already_running"}
    except Exception as e:
        conn = None
        if catch_up:
            await _guard_alert(agency_id, label, today, catch_up=True, detail=f"lock: {e}")
            return {"agency_id": agency_id, "status": "skipped_guard_unavailable"}
        await _guard_alert(agency_id, label, today, catch_up=False, detail=f"lock: {e}",
                           sends=auto_deliver)

    try:
        if auto_deliver:
            try:
                done = await _scheduled_delivery_done(agency_id, today,
                                                      include_briefings=catch_up)
            except Exception as e:
                if catch_up:
                    await _guard_alert(agency_id, label, today, catch_up=True,
                                       detail=f"read: {e}")
                    return {"agency_id": agency_id, "status": "skipped_guard_unavailable"}
                await _guard_alert(agency_id, label, today, catch_up=False,
                                   detail=f"read: {e}")
                done = False
            if done:
                logger.info(f"{label}: delivery for {agency_id} on {today} is already "
                            f"recorded - nothing to do")
                if catch_up:
                    await _alert_if_delivery_unconfirmed(agency_id, today)
                return {"agency_id": agency_id, "status": "already_done"}
        return await _run_cycle_with_retry(
            agency_id, label=label, auto_deliver=auto_deliver,
            lookback_hours=lookback_hours,
            scheduled_slot=today.isoformat() if auto_deliver else None,
            send_if_claim_unavailable=not catch_up)
    finally:
        await _unlock(conn, key)


# A delivery younger than this may simply still be in progress.
UNCONFIRMED_AFTER_S = 300


async def _alert_if_delivery_unconfirmed(agency_id: str, day) -> None:
    """Tell a person, once a day, when today's briefing exists but its scheduled
    e-mail was never confirmed. Sends nothing to recipients and changes no row.

    The briefing is saved before the e-mail, so a process that stops between the
    two leaves a briefing with no delivery time. Every later catch-up then finds
    "a briefing for today" and correctly does not send a second one - which,
    without this alert, would mean nobody is told the e-mail may not have gone.
    Never raises: a database that cannot be read is logged and left for the
    next hourly pass.
    """
    try:
        from app.bulletin_intelligence import bulletin_store
        claim = await bulletin_store.scheduled_delivery_claim(agency_id, day.isoformat())
        result = str((claim or {}).get("result") or "")
        if result in ("delivered", "dry_run"):
            return
        start, end = et_day_bounds_utc(day)
        briefings = await bulletin_store.todays_briefing_deliveries(agency_id, start, end)
    except Exception as e:
        logger.warning(f"Unconfirmed-delivery check for {agency_id} ({day}) skipped: {e}")
        return
    if any(b["delivered_at"] for b in briefings):
        return  # an e-mail did go out today (an operator's send, for example)

    now = datetime.now(timezone.utc)
    if claim:
        since = et_instant(claim.get("sent_at"))
        briefing_id = claim.get("briefing_id") or (briefings[-1]["briefing_id"] if briefings else "")
    elif briefings:
        since = briefings[-1]["generated_at"]
        briefing_id = briefings[-1]["briefing_id"]
    else:
        return
    if since is not None and (now - since).total_seconds() < UNCONFIRMED_AFTER_S:
        return  # may still be in progress; the next pass looks again

    if result == "started":
        state = ("a scheduled send was STARTED and never confirmed. The process may have "
                 "stopped just before the e-mail, or just after it")
    elif result == "error":
        state = "the scheduled send was attempted and recorded as FAILED"
    else:
        state = ("a briefing was generated and stored, and no scheduled send is recorded "
                 "for it")
    await send_alert(
        subject=f"[DocuAction] Bulletin e-mail NOT CONFIRMED — {agency_id} ({day})",
        body=(f"Today's briefing for {agency_id} ({day}, ET) is stored and live, but its "
              f"e-mail is not confirmed: {state}.\n\n"
              f"Briefing: {briefing_id}\n\n"
              f"The e-mail may or may not have gone out. The scheduler will NOT send it "
              f"(again) by itself. Check with a recipient or the mail provider's activity "
              f"log; to send it: POST /api/v1/bulletin/send/{agency_id}/{briefing_id}"),
        # A failed send shares the key of the alert raised when it failed, so one
        # process does not report the same failure twice in a day.
        reason_key=(f"send-failed:{agency_id}" if result == "error"
                    else f"unconfirmed:{agency_id}"),
    )


def et_instant(value):
    """An aware datetime from an ISO string or datetime (naive taken as UTC), or None."""
    if value is None or value == "":
        return None
    if not hasattr(value, "astimezone"):
        try:
            value = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


async def _guard_alert(agency_id: str, label: str, day, *, catch_up: bool,
                       detail: str, sends: bool = True) -> None:
    if not sends:
        # The Sunday preview e-mails nothing, so there is no second copy to warn of.
        subject = f"[DocuAction] Bulletin preview ran WITHOUT its single-run guard — {agency_id} ({day})"
        body = (f"The {label} for {agency_id} on {day} (ET) ran, but the database could "
                f"not provide the single-run lock.\n\n"
                f"Detail: {detail}\n\n"
                f"This run sends no e-mail. If a second instance was running at the same "
                f"time, the preview may have been generated twice (cost only).")
        key = f"single-run:unguarded-preview:{agency_id}"
    elif catch_up:
        subject = f"[DocuAction] Bulletin catch-up HELD — {agency_id} ({day})"
        body = (f"The {label} for {agency_id} on {day} (ET) did not run because the "
                f"database could not confirm whether today's bulletin was already sent.\n\n"
                f"Detail: {detail}\n\n"
                f"Nothing was generated or e-mailed by the catch-up. Check today's "
                f"delivery; if it is missing, run it by hand: POST /api/v1/bulletin/run/"
                f"{agency_id}?auto_deliver=true")
        key = f"single-run:catch-up:{agency_id}"
    else:
        subject = f"[DocuAction] Bulletin ran WITHOUT its single-run guard — {agency_id} ({day})"
        body = (f"The {label} for {agency_id} on {day} (ET) ran, but the database could "
                f"not provide the single-run lock or delivery claim.\n\n"
                f"Detail: {detail}\n\n"
                f"The run went ahead so that the bulletin was not missed. If a second "
                f"instance was running at the same time, a second copy may have been sent.")
        key = f"single-run:unguarded:{agency_id}"
    await send_alert(subject=subject, body=body, reason_key=key)


# ── Alerting ────────────────────────────────────────────────────────────────
async def send_alert(subject: str, body: str, *, reason_key: str = "") -> None:
    """Email an operator when the bulletin pipeline has a problem.

    De-duped per (ET-date, reason_key): the watchdog runs hourly, so without this
    a persistent failure would email every hour. Pass a stable reason_key to
    collapse repeats; pass "" to always send.
    """
    stamp = None
    if reason_key:
        stamp = (datetime.now(ET).strftime("%Y-%m-%d"), reason_key)
        if stamp in _alerted:
            logger.info(f"Alert suppressed (already sent today): {reason_key}")
            return
        _alerted.add(stamp)       # reserved now; given back if the send fails

    key = os.getenv("SENDGRID_API_KEY", "")
    if not key:
        # Nothing was sent, so nothing is de-duplicated: once a key is configured
        # the next occurrence of this reason is e-mailed the same day.
        _alerted.discard(stamp)
        logger.error(f"[ALERT — no SENDGRID_API_KEY, logging only] {subject}\n{body}")
        return
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0)) as client:
            resp = await client.post(
                "https://api.sendgrid.com/v3/mail/send",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json={
                    "personalizations": [{"to": [{"email": ALERT_EMAIL}]}],
                    "from": {"email": ALERT_FROM, "name": "DocuAction Bulletin Monitor"},
                    "subject": subject,
                    "content": [{"type": "text/plain", "value": body}],
                },
            )
            resp.raise_for_status()
        logger.info(f"Alert emailed to {ALERT_EMAIL}: {subject}")
    except Exception as e:
        _alerted.discard(stamp)   # not accepted: the next occurrence tries again
        logger.error(f"Failed to send alert email ({subject}): {e}")


# ── Cycle runner with retry + alert ──────────────────────────────────────────
async def _run_cycle_with_retry(agency_id: str, *, label: str,
                                 auto_deliver: bool, lookback_hours: int,
                                 scheduled_slot=None,
                                 send_if_claim_unavailable: bool = False) -> dict:
    """Run a daily cycle with retries; alert ALERT_EMAIL if it ultimately fails.

    A run counts as failed if it raises, returns an explicit error, or comes back
    with no articles in the briefing. 'already_running' is treated as success when
    nothing is to be sent, or the running cycle sends. A delivery waits out a
    running cycle that does not send. Returns the last result dict (possibly an error dict).
    """
    from app.bulletin_intelligence.engine import run_daily_cycle, get_agency

    agency = get_agency(agency_id)
    if not agency:
        logger.warning(f"{label}: agency {agency_id} not registered — skipping")
        return {"error": f"agency {agency_id} not registered"}

    last_error = ""
    guard_waits = 0  # counted apart from the attempts, which stay for real failures
    for attempt in range(1, MAX_CYCLE_ATTEMPTS + 1):
        try:
            logger.info(f"{label}: {agency.name} attempt {attempt}/{MAX_CYCLE_ATTEMPTS} "
                        f"(deliver={auto_deliver}, lookback={lookback_hours}h)")
            kwargs = dict(agency_id=agency_id, auto_deliver=auto_deliver,
                          lookback_hours=lookback_hours)
            if scheduled_slot:
                kwargs.update(scheduled_slot=scheduled_slot,
                              send_if_claim_unavailable=send_if_claim_unavailable)
            result = await run_daily_cycle(**kwargs)

            # A manual run that e-mails nothing must not stand in for the
            # delivery. The delivery claim still allows only one e-mail.
            while (auto_deliver and result.get("status") == "already_running"
                   and not result.get("delivering") and guard_waits < MAX_GUARD_WAITS):
                guard_waits += 1
                logger.info(f"{label}: a cycle that sends no e-mail is running for "
                            f"{agency_id} — waiting ({guard_waits}/{MAX_GUARD_WAITS})")
                await asyncio.sleep(RETRY_BACKOFF_S)
                result = await run_daily_cycle(**kwargs)

            if result.get("status") == "already_running":
                if not auto_deliver or result.get("delivering"):
                    logger.info(f"{label}: cycle already running for {agency_id} — leaving it")
                    return result
                last_error = "another cycle was still running; nothing was e-mailed"
                logger.error(f"{label}: {last_error}")
                break

            count = result.get("in_briefing", result.get("article_count", 0)) or 0
            if result.get("error"):
                last_error = str(result["error"])
                logger.error(f"{label}: attempt {attempt} returned error: {last_error}")
            elif count < MIN_VALID_ARTICLES:
                last_error = f"briefing produced 0 articles (result={result})"
                logger.error(f"{label}: attempt {attempt} — {last_error}")
            elif auto_deliver and _delivery_status(result) == "error":
                # The briefing was built and is live, but the e-mail did not go
                # out. This branch used to test result["status"], which the
                # cycle always sets to "delivered", so a failed send was neither
                # retried nor alerted. It is NOT retried here either: a retry
                # rebuilds the whole briefing, and a send that timed out may in
                # fact have been accepted. A person decides, with one call.
                delivery = result.get("delivery") or {}
                last_error = f"delivery failed: {delivery.get('error') or 'send refused'}"
                logger.error(f"{label}: attempt {attempt} — {last_error}")
                briefing_id = result.get("briefing_id")
                await send_alert(
                    subject=(f"[DocuAction] Bulletin built but NOT e-mailed — "
                             f"{agency.short_name} ({label})"),
                    body=(
                        f"The {label} cycle for {agency.name} built briefing {briefing_id}, "
                        f"which is live, but the e-mail send failed.\n\n"
                        f"Time (ET): {datetime.now(ET).strftime('%Y-%m-%d %H:%M:%S %Z')}\n"
                        f"Error: {last_error}\n\n"
                        f"The scheduler will NOT send it again by itself, because a failed "
                        f"send cannot always be told from an accepted one. To send it: "
                        f"POST /api/v1/bulletin/send/{agency_id}/{briefing_id}"
                    ),
                    reason_key=f"send-failed:{agency_id}",
                )
                return result
            elif auto_deliver and _delivery_status(result) == "skipped_empty":
                # Nothing was sent and the day's claim is unused: try again, and
                # tell a person if the attempts run out.
                last_error = "the briefing rendered no stories; nothing was e-mailed"
                logger.error(f"{label}: attempt {attempt} — {last_error}")
            elif auto_deliver and _delivery_status(result) == "skipped_claim_unavailable":
                await _guard_alert(agency_id, label, et_date(datetime.now(ET)), catch_up=True,
                                   detail=f"delivery claim unavailable; briefing "
                                          f"{result.get('briefing_id')} is live, not e-mailed")
                return result
            elif _delivery_status(result) == "skipped_duplicate":
                logger.info(f"{label}: today's delivery for {agency_id} was already claimed "
                            f"by another instance — nothing sent")
                return result
            else:
                if (result.get("delivery") or {}).get("claim") == "unavailable":
                    await _guard_alert(agency_id, label, et_date(datetime.now(ET)),
                                       catch_up=False, detail="delivery claim unavailable")
                # Report what delivery actually addressed, not the config list —
                # since the recipients table took over, those can differ.
                delivery = result.get("delivery") or {}
                sent_to = (f"{delivery.get('recipients')} recipient(s) via "
                           f"{delivery.get('recipient_source')}"
                           if delivery else "no delivery attempted")
                logger.info(f"{label} complete: {count} articles → {sent_to}")
                return result
        except Exception as e:
            last_error = f"{type(e).__name__}: {e}"
            logger.error(f"{label}: attempt {attempt} raised: {last_error}")

        if attempt < MAX_CYCLE_ATTEMPTS:
            await asyncio.sleep(RETRY_BACKOFF_S)

    # Exhausted all attempts — alert a human.
    await send_alert(
        subject=f"[DocuAction] Bulletin FAILED this morning — {agency.short_name} ({label})",
        body=(
            f"The {label} cycle for {agency.name} failed after {MAX_CYCLE_ATTEMPTS} attempts.\n\n"
            f"Time (ET): {datetime.now(ET).strftime('%Y-%m-%d %H:%M:%S %Z')}\n"
            f"Agency: {agency_id}\n"
            f"Deliver: {auto_deliver}\nLookback: {lookback_hours}h\n\n"
            f"Last error:\n{last_error}\n\n"
            f"The bulletin was NOT delivered. Do not count on an automatic retry: "
            f"the hourly watchdog runs again only while no briefing at all is stored "
            f"for today, and an attempt that built a briefing (even an empty one) "
            f"stops it. To recover it now: POST /api/v1/bulletin/run/{agency_id}?"
            f"auto_deliver=true&lookback_hours={lookback_hours}"
        ),
        reason_key=f"{label}:{agency_id}",
    )
    return {"error": last_error or "cycle failed"}


def _delivery_status(result: dict) -> str:
    return str((result.get("delivery") or {}).get("status") or "")


# ── Delivery entry points (called by APScheduler jobs) ───────────────────────
async def run_weekday_delivery(agency_id: str):
    """Tue–Sat 1 AM ET — run and deliver the last-24h briefing."""
    await _run_scheduled(agency_id, label="weekday delivery",
                         auto_deliver=True, lookback_hours=24)


async def run_monday_delivery(agency_id: str):
    """Monday 1 AM ET — deliver Friday + Sat + Sun combined (72h lookback)."""
    await _run_scheduled(agency_id, label="Monday weekend-rollup delivery",
                         auto_deliver=True, lookback_hours=72)


async def run_weekend_collection(agency_id: str):
    """Sunday 8 PM ET preview — generate but do NOT deliver (held for review)."""
    await _run_scheduled(agency_id, label="Sunday preview (no send)",
                         auto_deliver=False, lookback_hours=48)


async def trigger_all_agencies(mode: str):
    """Trigger the correct cycle for all registered agencies.

    Coroutine job: AsyncIOScheduler awaits it directly on the scheduler's event
    loop, so it never runs in a worker thread and never calls get_event_loop()
    (the source of the 'no current event loop in thread ThreadPoolExecutor' error).
    Per-agency failures are isolated via return_exceptions so one bad agency can't
    abort the others."""
    try:
        from app.bulletin_intelligence.engine import list_agencies
        agencies = list_agencies()
        coros = []
        for agency in agencies:
            if mode == "weekday":
                coros.append(run_weekday_delivery(agency.agency_id))
            elif mode == "monday":
                coros.append(run_monday_delivery(agency.agency_id))
            elif mode == "preview":
                coros.append(run_weekend_collection(agency.agency_id))
        if coros:
            await asyncio.gather(*coros, return_exceptions=True)
    except Exception as e:
        logger.error(f"Scheduler trigger error: {e}")


# Named coroutine wrappers so AsyncIOScheduler unambiguously detects each job as a
# coroutine (awaited on the loop), replacing the old sync lambdas that were
# dispatched to a thread pool.
async def _job_preview():
    await trigger_all_agencies("preview")


async def _job_monday():
    await trigger_all_agencies("monday")


async def _job_weekday():
    await trigger_all_agencies("weekday")


# ── Self-healing catch-up watchdog ───────────────────────────────────────────
def _todays_delivery_plan(now_et: datetime):
    """What SHOULD have been delivered today, given the day of week.

    Returns (label, lookback_hours) for a delivery day, or None for Sunday
    (preview-only, nothing auto-delivered).
    """
    dow = now_et.weekday()  # Mon=0 .. Sun=6
    if dow == 6:            # Sunday — preview only, no morning delivery
        return None
    if dow == 0:            # Monday — weekend rollup
        return ("weekday catch-up (Monday rollup)", 72)
    return ("weekday catch-up", 24)  # Tue–Sat


def _has_briefing_for_today(agency_id: str) -> bool:
    """True if a briefing was already generated for this agency today.

    "Today" is the Eastern date, taken from each briefing's `generated_at`.
    This is what THIS process remembers; the catch-up also asks the database
    (see _scheduled_delivery_done), because a restarted or second process may
    remember nothing.
    """
    try:
        from app.bulletin_intelligence.engine import _briefings
    except Exception:
        return False
    # Eastern date, from when the briefing was generated. This used to compare
    # the briefing-id prefix with the container's local date.
    today = et_date(datetime.now(ET))
    prefix = f"{agency_id}_{today.strftime('%Y%m%d')}"
    for bid, briefing in list(_briefings.items()):
        if getattr(briefing, "agency_id", None) != agency_id:
            continue
        generated = et_date(getattr(briefing, "generated_at", None))
        if generated == today or (generated is None and bid.startswith(prefix)):
            return True
    return False


async def ensure_todays_briefing(*, source: str = "watchdog"):
    """Self-heal: if today is a delivery day, it's past run-time, and there is
    no briefing for an agency yet, run the cycle now and deliver.

    This is the safety net APScheduler can't provide: a process that boots AFTER
    1 AM never fires today's cron, but this catch-up does. Idempotent — once a
    briefing exists for today, it does nothing.
    """
    try:
        from app.bulletin_intelligence.engine import list_agencies
    except Exception as e:
        logger.warning(f"Catch-up ({source}) skipped — engine unavailable: {e}")
        return

    for agency in list_agencies():
        # The plan is read per agency: an earlier agency's cycle can run past
        # midnight, and the next agency must then be judged on the new Eastern
        # date (too early, Sunday, or its own label and lookback), never run
        # under the previous day's plan and claim the new day's slot.
        now_et = datetime.now(ET)
        plan = _todays_delivery_plan(now_et)
        if plan is None:
            return  # Sunday — nothing to deliver in the morning
        if (now_et.hour, now_et.minute) < (RUN_HOUR, RUN_MINUTE):
            return  # too early — the scheduled job hasn't been due yet
        label, lookback = plan
        if _has_briefing_for_today(agency.agency_id):
            # Already generated today — nothing to heal. But "generated" is not
            # "e-mailed": say so, once, if the e-mail was never confirmed.
            await _alert_if_delivery_unconfirmed(agency.agency_id, et_date(now_et))
            continue
        logger.warning(
            f"Catch-up ({source}): no briefing for {agency.agency_id} today and it's "
            f"{now_et.strftime('%H:%M %Z')} — running {label} now"
        )
        await _run_scheduled(
            agency.agency_id, label=label, auto_deliver=True, lookback_hours=lookback,
            catch_up=True, day=et_date(now_et),
        )


async def _watchdog_tick():
    """Hourly self-heal. Coroutine job: awaited on the scheduler's event loop, so
    there is no get_event_loop()/thread-pool involvement. This is the fix for the
    'Watchdog tick error: There is no current event loop in thread
    ThreadPoolExecutor-0_0' — a sync job was being run in a worker thread that has
    no event loop."""
    try:
        await ensure_todays_briefing(source="watchdog")
    except Exception as e:
        logger.error(f"Watchdog tick error: {e}")


async def _startup_catchup():
    """Run a catch-up shortly after boot so a redeploy that missed the 1 AM cron
    still recovers the morning bulletin without waiting for the hourly watchdog."""
    await asyncio.sleep(60)  # let hydrate_from_store finish restoring prior state
    try:
        await ensure_todays_briefing(source="startup")
    except Exception as e:
        logger.error(f"Startup catch-up error: {e}")


# ── Scheduler wiring ─────────────────────────────────────────────────────────
def start_scheduler():
    """Start APScheduler with the client-agreed schedule, self-healing enabled."""
    global _scheduler
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from apscheduler.triggers.cron import CronTrigger
        from apscheduler.triggers.interval import IntervalTrigger

        _scheduler = AsyncIOScheduler(timezone=ET)

        # coalesce=True: if multiple fires are pending (process was paused), run
        # once. misfire_grace_time: still run a late job instead of skipping it.
        job_defaults = dict(coalesce=True, misfire_grace_time=MISFIRE_GRACE_S,
                            replace_existing=True)

        # Sunday 8 PM ET — preview run (generate but do NOT auto-deliver)
        _scheduler.add_job(
            _job_preview,
            CronTrigger(day_of_week="sun", hour=PREVIEW_HOUR, minute=0, timezone=ET),
            id="sunday_preview",
            name=f"Sunday {PREVIEW_HOUR}:00 ET — Preview for review (no auto-send)",
            **job_defaults,
        )

        # Monday 12:01 AM ET — weekend rollup (72h) + deliver
        _scheduler.add_job(
            _job_monday,
            CronTrigger(day_of_week="mon", hour=RUN_HOUR, minute=RUN_MINUTE, timezone=ET),
            id="monday_delivery",
            name=f"Monday {RUN_HOUR:02d}:{RUN_MINUTE:02d} ET — Weekend Rollup + Delivery",
            **job_defaults,
        )

        # Tuesday–Saturday 12:01 AM ET — daily 24h briefing + deliver
        _scheduler.add_job(
            _job_weekday,
            CronTrigger(day_of_week="tue,wed,thu,fri,sat", hour=RUN_HOUR, minute=RUN_MINUTE, timezone=ET),
            id="weekday_delivery",
            name=f"Tue-Sat {RUN_HOUR:02d}:{RUN_MINUTE:02d} ET — Daily Briefing + Delivery",
            **job_defaults,
        )

        # Hourly self-healing watchdog — recovers any missed morning delivery
        # (e.g. a redeploy that started after the cron fire time).
        _scheduler.add_job(
            _watchdog_tick,
            IntervalTrigger(hours=1, timezone=ET),
            id="bulletin_watchdog",
            name="Hourly watchdog — ensure today's briefing exists",
            coalesce=True, misfire_grace_time=600, replace_existing=True,
        )

        _scheduler.start()
        logger.info(
            f"Bulletin scheduler started — Sun {PREVIEW_HOUR}:00 preview + "
            f"Mon-Sat {RUN_HOUR:02d}:{RUN_MINUTE:02d} delivery; hourly self-heal watchdog active; "
            f"alerts → {ALERT_EMAIL}"
        )

        # Kick a one-shot catch-up after boot in case this start happened AFTER
        # today's scheduled time (the exact failure that dropped a morning).
        # Use get_running_loop() (start_scheduler runs inside the app's running
        # loop) instead of get_event_loop(), which raises on 3.10+ when no loop is
        # current. Keep a strong ref so the task isn't garbage-collected.
        try:
            global _startup_task
            _startup_task = asyncio.get_running_loop().create_task(_startup_catchup())
        except RuntimeError:
            # No running loop yet — fall back to a one-shot scheduler job so the
            # catch-up still fires without touching get_event_loop().
            from apscheduler.triggers.date import DateTrigger
            _scheduler.add_job(_startup_catchup, DateTrigger(run_date=None),
                               id="startup_catchup", replace_existing=True)
        except Exception as e:
            logger.warning(f"Startup catch-up not scheduled: {e}")

    except ImportError:
        logger.warning("APScheduler not installed — run: pip install apscheduler")
    except Exception as e:
        logger.error(f"Scheduler failed: {e}")


def stop_scheduler():
    global _scheduler
    if _scheduler and _scheduler.running:
        _scheduler.shutdown()
        logger.info("Bulletin scheduler stopped")


def scheduler_status() -> dict:
    """Observable scheduler state for the /health endpoint.

    Lets us confirm post-deploy that the scheduler (and the self-healing
    watchdog) actually started — i.e. that ENABLE_SCHEDULER is set on this box —
    without needing Railway access. `running: false` here means no morning
    delivery and no self-heal will happen, regardless of this code.
    """
    running = bool(_scheduler and getattr(_scheduler, "running", False))
    jobs = []
    if running:
        for j in _scheduler.get_jobs():
            nrt = getattr(j, "next_run_time", None)
            jobs.append({
                "id": j.id,
                "name": j.name,
                "next_run": nrt.isoformat() if nrt else None,
            })
    return {
        "running": running,
        "run_hour_et": RUN_HOUR,
        "run_minute_et": RUN_MINUTE,
        "run_time_et": f"{RUN_HOUR:02d}:{RUN_MINUTE:02d}",
        "alert_email": ALERT_EMAIL,
        "jobs": jobs,
    }
