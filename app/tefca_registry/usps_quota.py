"""USPS call budget: one interface, two implementations (2026-12-05, finding S-07).

  QuotaLimiter          in memory, one process. The default, and all there was
                        before this module. With N workers the real rate is N
                        times the budget, and a restart forgets it.
  PostgresQuotaLimiter  one row per USPS API product in `usps_call_quota`,
                        shared by every worker and instance that uses the SAME
                        DATABASE. Off unless USPS_SHARED_QUOTA is on, and it
                        needs migration 20261205_usps_call_quota.

Both answer `await acquire()` with a `QuotaDecision` and never raise. A caller
makes an outbound USPS call only when `decision.granted` is True. The decision
says WHY a call was refused, so a block USPS imposed (`Retry-After`) is not
reported as our own budget being spent (review finding S-11).

THE SHARED LIMITER FAILS CLOSED. If the database cannot be reached, is slow, or
the table is not there, `acquire()` answers "limiter_unavailable" and the caller
makes NO call. It does not fall back to the in-memory count: that would allow
exactly the uncounted calls the shared limiter exists to prevent.

WHAT IS STORED: a product name, the times of the calls granted in the last
window, and a time before which USPS asked not to be called. No address, no
credential, no token, no response.

WHAT "SHARED" COVERS: workers on one database. Two environments (or a laptop)
that use the same USPS application credentials against different databases
still each have a full budget.

No SQLAlchemy model is declared for the table on purpose. `init_database()` runs
`Base.metadata.create_all` at startup, and a model would have the application
create the table outside Alembic.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from collections import deque
from typing import Any, Awaitable, Callable, Dict, NamedTuple, Optional

logger = logging.getLogger("docuaction.tefca.usps_quota")

# https://devs.usps.com/getting-started: the default API product gives OAuth,
# Addresses and others "each with a quota of 60 calls per hour". The
# application's actual quota must be confirmed with USPS before operational
# use; set USPS_CALLS_PER_HOUR to the approved number.
DEFAULT_CALLS_PER_HOUR = 60.0
QUOTA_WINDOW_S = 3600.0

#: The products USPS counts separately. Also the primary keys of the table.
PRODUCT_ADDRESSES = "addresses"
PRODUCT_OAUTH = "oauth"

#: What a log line may say about the product and about a failure. Both are fixed
#: words chosen HERE: the value that reaches the logger is a literal from one of
#: these tables, never the caller's string and never text from an exception.
_LOG_PRODUCT = {PRODUCT_ADDRESSES: "addresses", PRODUCT_OAUTH: "oauth"}
_LOG_ERROR_CLASSES = frozenset({
    "TimeoutError", "CancelledError", "ConnectionError", "ConnectionRefusedError",
    "ConnectionResetError", "OSError", "RuntimeError", "KeyError", "TypeError", "ValueError",
    "DBAPIError", "OperationalError", "InterfaceError", "ProgrammingError", "IntegrityError",
    "InternalError", "QueryCanceledError", "LockNotAvailableError", "UndefinedTableError",
    "PostgresError", "InterfaceWarning", "TooManyConnectionsError",
    "CannotConnectNowError", "ConnectionDoesNotExistError",
    # permission, authentication, name resolution and TLS failures
    "PermissionError", "InsufficientPrivilegeError", "InvalidPasswordError",
    "InvalidAuthorizationSpecificationError", "ClientAuthenticationError",
    "CredentialUnavailableError", "gaierror", "SSLError", "SSLCertVerificationError",
})


def _log_product(product: Any) -> str:
    """A fixed word for the product, or 'unlisted'."""
    return _LOG_PRODUCT.get(product, "unlisted") if isinstance(product, str) else "unlisted"


def _log_error_class(exc: BaseException) -> str:
    """The exception's class name when it is on the list above, else 'unlisted'.
    Returned from the table, so the logged word is one written in this file."""
    name = type(exc).__name__
    for known in _LOG_ERROR_CLASSES:
        if known == name:
            return known
    return "unlisted"


#: Decision states. Counts and states are all this module ever reports.
STATE_GRANTED = "granted"
STATE_BUDGET_USED = "budget_used"              # our own approved limit is spent
STATE_RETRY_AFTER = "retry_after_block"        # USPS told us to stay away until a time
STATE_UNAVAILABLE = "limiter_unavailable"      # the limiter gave no answer



#: The most grant times one shared row may hold (the table has the same CHECK).
#: The row is rewritten on every grant, so this design suits a small approved
#: limit. A clamp only lowers the rate. An approved quota above this needs a
#: different table design (counted buckets), not a bigger number here.
SHARED_LIMIT_MAX = 1_000

#: How long one shared-limiter operation may take in all (connection checkout,
#: statements, commit) before the answer is "limiter_unavailable".
DEFAULT_SHARED_TIMEOUT_S = 2.0
SHARED_TIMEOUT_MAX_S = 10.0

SHARED_QUOTA_ENV = "USPS_SHARED_QUOTA"
TABLE = "usps_call_quota"


class QuotaDecision(NamedTuple):
    granted: bool
    state: str
    #: Seconds until a call may be allowed again; 0 when granted or unknown.
    retry_in_s: float = 0.0


def _env_float(name: str, default: float, *, maximum: Optional[float] = None,
               allow_zero: bool = False) -> float:
    """A finite number from the environment, or `default`. Positive, or zero
    when `allow_zero`; never above `maximum`. A typo in an App Service setting
    must not stop the module importing."""
    try:
        value = float(os.getenv(name, ""))
    except ValueError:
        return default
    if not math.isfinite(value) or value < 0 or (value == 0 and not allow_zero):
        return default
    return min(value, maximum) if maximum is not None else value


#: The longest a server-imposed block is kept, whatever `Retry-After` said. One
#: absurd header must not stop calls for good. USPS_RETRY_AFTER_BLOCK_MAX_S,
#: default one hour, never more than a day.
RETRY_AFTER_BLOCK_MAX_S = _env_float("USPS_RETRY_AFTER_BLOCK_MAX_S", 3600.0, maximum=86_400.0)


class _Counters:
    """What one worker has seen its limiter decide. Counts only."""

    def __init__(self) -> None:
        self.by_state: Dict[str, int] = {STATE_GRANTED: 0, STATE_BUDGET_USED: 0,
                                         STATE_RETRY_AFTER: 0, STATE_UNAVAILABLE: 0}
        self.last_state: Optional[str] = None

    def note(self, decision: QuotaDecision) -> QuotaDecision:
        self.by_state[decision.state] = self.by_state.get(decision.state, 0) + 1
        self.last_state = decision.state
        return decision


# ── In memory (one process) ──────────────────────────────────────────────────

class QuotaLimiter:
    """At most `calls_per_hour` calls in any rolling hour, per USPS API product.

    Refuses rather than waits: `try_acquire` answers at once, so a request path
    never sleeps for quota. `block_for` records a time USPS told us to stay away
    (a long `Retry-After`); nothing is acquired until it has passed.

    ONE PROCESS ONLY. See `PostgresQuotaLimiter` for the shared budget."""

    mode = "memory"

    def __init__(self, calls_per_hour: float, *, window_s: float = QUOTA_WINDOW_S,
                 clock=time.monotonic):
        self.limit = max(1, int(calls_per_hour))
        self.window_s = window_s
        self._clock = clock
        self._calls: deque = deque()
        self._blocked_until = 0.0
        self._counters = _Counters()

    def _prune(self, now: float) -> None:
        while self._calls and now - self._calls[0] >= self.window_s:
            self._calls.popleft()

    def try_acquire(self) -> bool:
        return self.decide().granted

    def decide(self) -> QuotaDecision:
        """Take one slot if there is one, and say why not when there is not.
        There is no `await` in here, so two tasks of one event loop cannot both
        take the last slot."""
        now = self._clock()
        if now < self._blocked_until:
            return self._counters.note(QuotaDecision(False, STATE_RETRY_AFTER,
                                                     self._blocked_until - now))
        self._prune(now)
        if len(self._calls) >= self.limit:
            return self._counters.note(QuotaDecision(
                False, STATE_BUDGET_USED, max(0.0, self._calls[0] + self.window_s - now)))
        self._calls.append(now)
        return self._counters.note(QuotaDecision(True, STATE_GRANTED))

    def block_for(self, seconds: float) -> None:
        seconds = min(max(0.0, seconds), RETRY_AFTER_BLOCK_MAX_S)
        self._blocked_until = max(self._blocked_until, self._clock() + seconds)

    def retry_in(self) -> float:
        """Seconds until a call would be allowed again (0 when one is)."""
        now = self._clock()
        self._prune(now)
        waits = [self._blocked_until - now]
        if len(self._calls) >= self.limit:
            waits.append(self._calls[0] + self.window_s - now)
        return max(0.0, *waits)

    # The interface the client uses. Same shape as the shared limiter's.
    async def acquire(self) -> QuotaDecision:
        return self.decide()

    async def block(self, seconds: float) -> None:
        self.block_for(seconds)

    def snapshot(self) -> Dict[str, Any]:
        now = self._clock()
        self._prune(now)
        return {"mode": self.mode, "shared_across_workers": False,
                "limit_per_hour": self.limit, "used_in_window": len(self._calls),
                "retry_in_s": int(math.ceil(self.retry_in())),
                "retry_after_block": now < self._blocked_until,
                "decisions": dict(self._counters.by_state)}


# ── Shared (PostgreSQL) ──────────────────────────────────────────────────────
# One row per product. `call_times` holds the grant times still inside the
# window; every grant rewrites it without the ones that have aged out, so the
# table never grows and needs no cleanup job.
#
# ATOMICITY. The grant is ONE statement. On a conflict PostgreSQL locks the
# existing row and evaluates the DO UPDATE ... WHERE against its latest
# committed version, and the WHERE reads nothing but that row's own columns. So
# two workers that both see one slot left cannot both take it: the second waits
# for the first to commit, re-reads the row, and is refused. A returned row is a
# grant; no row is a refusal. The statement runs in its own short transaction
# (two timeouts are set, then the statement, then commit), so the row lock is
# held for about one round trip to the database.
#
# The table name is written out in each statement rather than interpolated:
# nothing in these strings is built at run time, and every value is a bound
# parameter.
#
# CLOCK. Every time is the database's (`statement_timestamp()`). Workers' own
# clocks are never compared with each other. `statement_timestamp()` is taken
# when the statement starts, before any wait for the row lock, so a grant made
# after a wait is recorded slightly early - by less than the lock timeout.

_ACQUIRE_SQL = """
INSERT INTO usps_call_quota AS q (product, call_times, updated_at)
VALUES (:product, ARRAY[statement_timestamp()], statement_timestamp())
ON CONFLICT (product) DO UPDATE
   SET call_times = ARRAY(
           SELECT t FROM unnest(q.call_times) AS t
            WHERE t > statement_timestamp()
                      - make_interval(secs => CAST(:window_s AS double precision))
            ORDER BY t) || statement_timestamp(),
       updated_at = statement_timestamp()
 WHERE (q.blocked_until IS NULL OR q.blocked_until <= statement_timestamp())
   AND (SELECT count(*) FROM unnest(q.call_times) AS t
         WHERE t > statement_timestamp()
                   - make_interval(secs => CAST(:window_s AS double precision))
       ) < CAST(:limit AS integer)
RETURNING cardinality(q.call_times) AS used
"""

# Read only, and only after a refusal: which of the two reasons, and how long.
_STATE_SQL = """
SELECT (SELECT count(*) FROM unnest(q.call_times) AS t
         WHERE t > statement_timestamp()
                   - make_interval(secs => CAST(:window_s AS double precision))) AS used,
       COALESCE(EXTRACT(EPOCH FROM (q.blocked_until - statement_timestamp())), 0) AS blocked_s,
       COALESCE(EXTRACT(EPOCH FROM (
           (SELECT min(t) FROM unnest(q.call_times) AS t
             WHERE t > statement_timestamp()
                       - make_interval(secs => CAST(:window_s AS double precision)))
           + make_interval(secs => CAST(:window_s AS double precision))
           - statement_timestamp())), 0) AS oldest_leaves_s
  FROM usps_call_quota AS q
 WHERE q.product = :product
"""

_BLOCK_SQL = """
INSERT INTO usps_call_quota AS q (product, call_times, blocked_until, updated_at)
VALUES (:product, ARRAY[]::timestamptz[],
        statement_timestamp() + make_interval(secs => CAST(:seconds AS double precision)),
        statement_timestamp())
ON CONFLICT (product) DO UPDATE
   SET blocked_until = GREATEST(q.blocked_until, EXCLUDED.blocked_until),
       updated_at = statement_timestamp()
"""

_TIMEOUTS_SQL = ("SELECT set_config('lock_timeout', :ms, true), "
                 "set_config('statement_timeout', :ms, true)")


class PostgresQuotaStore:
    """The three statements, each in its own short transaction on its own
    connection from the application's engine.

    NEVER the request's session: a slot must stay spent when the request that
    took it rolls back, and the row lock must be held for one statement, not for
    the length of a request."""

    def __init__(self, engine_factory: Optional[Callable[[], Any]] = None,
                 *, statement_timeout_s: float = DEFAULT_SHARED_TIMEOUT_S * 0.75):
        self._engine_factory = engine_factory
        self._statement_timeout_ms = str(max(1, int(statement_timeout_s * 1000)))

    def _engine(self):
        if self._engine_factory is not None:
            return self._engine_factory()
        from app.core.database import _get_engine
        return _get_engine()

    async def acquire(self, product: str, limit: int, window_s: float) -> Dict[str, Any]:
        from sqlalchemy import text

        params = {"product": product, "limit": int(limit), "window_s": float(window_s)}
        async with self._engine().begin() as conn:
            await conn.execute(text(_TIMEOUTS_SQL), {"ms": self._statement_timeout_ms})
            row = (await conn.execute(text(_ACQUIRE_SQL), params)).first()
            if row is not None:
                return {"granted": True, "used": int(row[0])}
            state = (await conn.execute(
                text(_STATE_SQL), {"product": product, "window_s": float(window_s)})).first()
        if state is None:                 # refused, then the row vanished: say nothing more
            return {"granted": False, "used": None, "blocked_s": 0.0, "oldest_leaves_s": 0.0}
        return {"granted": False, "used": int(state[0]),
                "blocked_s": float(state[1] or 0.0), "oldest_leaves_s": float(state[2] or 0.0)}

    async def block(self, product: str, seconds: float) -> None:
        from sqlalchemy import text

        async with self._engine().begin() as conn:
            await conn.execute(text(_TIMEOUTS_SQL), {"ms": self._statement_timeout_ms})
            await conn.execute(text(_BLOCK_SQL), {"product": product, "seconds": float(seconds)})


def _unavailable_reason(exc: BaseException) -> str:
    """timeout | table_missing | other, from exception CLASS NAMES only."""
    names, seen, current = [], 0, exc
    while current is not None and seen < 6:
        names.append(type(current).__name__)
        current = getattr(current, "orig", None) or current.__cause__
        seen += 1
    if any("UndefinedTable" in n for n in names):
        return "table_missing"
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or any(
            n in ("QueryCanceledError", "LockNotAvailableError") or "Timeout" in n
            for n in names):
        return "timeout"
    return "other"


class PostgresQuotaLimiter:
    """The shared budget for one USPS API product. Never raises; fails closed."""

    mode = "shared_postgres"

    def __init__(self, product: str, calls_per_hour: float, *,
                 window_s: float = QUOTA_WINDOW_S, store=None,
                 timeout_s: Optional[float] = None, clock=time.monotonic):
        self.product = product
        wanted = max(1, int(calls_per_hour))
        self.limit = min(wanted, SHARED_LIMIT_MAX)
        if self.limit != wanted:
            logger.warning("USPS shared quota: limit %d is above the most the shared "
                           "limiter holds; using %d", wanted, self.limit)
        self.window_s = window_s
        self.timeout_s = (timeout_s if timeout_s is not None else _env_float(
            "USPS_QUOTA_DB_TIMEOUT_S", DEFAULT_SHARED_TIMEOUT_S, maximum=SHARED_TIMEOUT_MAX_S))
        # The database gives up first (lock and statement timeouts at three
        # quarters of the budget); `wait_for` is the backstop, and the only
        # bound on waiting for a pooled connection.
        self._store = store if store is not None else PostgresQuotaStore(
            statement_timeout_s=self.timeout_s * 0.75)
        self._clock = clock
        # This worker's own copy of a server-imposed block. It is checked first
        # (no database round trip while USPS has told THIS worker to stay away)
        # and it still holds when the shared block could not be written.
        self._local_blocked_until = 0.0
        self._counters = _Counters()
        self._last_used: Optional[int] = None
        self._last_retry_in_s = 0.0
        self._last_answer_at = 0.0
        self._last_error: Optional[str] = None
        self._unavailable_reasons: Dict[str, int] = {"timeout": 0, "table_missing": 0,
                                                     "other": 0}

    async def _bounded(self, operation: Callable[[], Awaitable[Any]]) -> Any:
        return await asyncio.wait_for(operation(), timeout=self.timeout_s)

    def _unavailable(self, exc: BaseException) -> QuotaDecision:
        # The exception's CLASS NAME only. Driver messages can carry a host
        # name or a connection string.
        self._last_error = type(exc).__name__
        self._last_retry_in_s = 0.0
        reason = _unavailable_reason(exc)
        self._unavailable_reasons[reason] += 1
        # Event USPS-QUOTA-UNAVAILABLE. Every argument is a fixed word: the
        # product from _LOG_PRODUCT, the reason from _unavailable_reason's three
        # values, the error class from _LOG_ERROR_CLASSES.
        logger.warning("USPS-QUOTA-UNAVAILABLE no USPS call will be made "
                       "product=%s reason=%s error_class=%s",
                       _log_product(self.product), reason, _log_error_class(exc))
        return self._counters.note(QuotaDecision(False, STATE_UNAVAILABLE))

    async def acquire(self) -> QuotaDecision:
        now = self._clock()
        if now < self._local_blocked_until:
            self._last_answer_at = now
            self._last_retry_in_s = self._local_blocked_until - now
            return self._counters.note(QuotaDecision(False, STATE_RETRY_AFTER,
                                                     self._last_retry_in_s))
        try:
            answer = await self._bounded(
                lambda: self._store.acquire(self.product, self.limit, self.window_s))
            granted = answer["granted"]
            if not isinstance(granted, bool):
                # Not an answer. A truthy non-boolean must not be read as
                # "budget used", nor anything else as a grant.
                raise TypeError("quota store answer is not a boolean")
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001 — fail closed on anything at all
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            return self._unavailable(exc)

        self._last_error = None
        self._last_answer_at = self._clock()      # the wait is as of the answer
        self._last_used = answer.get("used")
        if granted:
            self._last_retry_in_s = 0.0
            return self._counters.note(QuotaDecision(True, STATE_GRANTED))
        blocked_s = max(0.0, float(answer.get("blocked_s") or 0.0))
        if blocked_s > 0:
            self._last_retry_in_s = blocked_s
            return self._counters.note(QuotaDecision(False, STATE_RETRY_AFTER, blocked_s))
        self._last_retry_in_s = max(0.0, float(answer.get("oldest_leaves_s") or 0.0))
        return self._counters.note(QuotaDecision(False, STATE_BUDGET_USED,
                                                 self._last_retry_in_s))

    async def block(self, seconds: float) -> None:
        seconds = min(max(0.0, seconds), RETRY_AFTER_BLOCK_MAX_S)
        self._local_blocked_until = max(self._local_blocked_until, self._clock() + seconds)
        await self.publish_block(seconds)

    async def publish_block(self, seconds: float) -> None:
        """Tell the other workers only. A caller that is about to wait the time
        out itself uses this, so it is not refused by its own copy on waking."""
        seconds = min(max(0.0, seconds), RETRY_AFTER_BLOCK_MAX_S)
        try:
            await self._bounded(lambda: self._store.block(self.product, seconds))
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            # This worker still honours the block (above). The others learn of
            # it from USPS, or fail closed if the limiter is still down.
            self._last_error = type(exc).__name__
            # Event USPS-QUOTA-BLOCK-NOT-STORED; fixed words only, as above.
            logger.warning("USPS-QUOTA-BLOCK-NOT-STORED product=%s error_class=%s",
                           _log_product(self.product), _log_error_class(exc))

    def snapshot(self) -> Dict[str, Any]:
        """As this worker last saw it. No database call: /health must stay a
        liveness probe. The shared count moves with every other worker, so
        `used_in_window` is the figure at this worker's last attempt."""
        local_block = max(0.0, self._local_blocked_until - self._clock())
        # The last answer's wait, less the time that has passed since.
        remaining = max(0.0, self._last_retry_in_s - (self._clock() - self._last_answer_at))
        return {"mode": self.mode, "shared_across_workers": True,
                "limit_per_hour": self.limit,
                "used_in_window": self._last_used,
                "used_in_window_is": "as of this worker's last attempt",
                "retry_in_s": int(math.ceil(max(local_block, remaining
                                                if self._counters.last_state in
                                                (STATE_BUDGET_USED, STATE_RETRY_AFTER) else 0.0))),
                "retry_after_block": (local_block > 0
                                      or self._counters.last_state == STATE_RETRY_AFTER),
                "last_state": self._counters.last_state,
                "last_error": self._last_error,
                "unavailable_reasons": dict(self._unavailable_reasons),
                "decisions": dict(self._counters.by_state)}


class RefusingQuotaLimiter:
    """Grants nothing. Stands in when USPS_SHARED_QUOTA holds a value that is
    neither on nor off: reading that as "off" would quietly run the per-process
    budget in a deployment that asked for something else."""

    mode = "invalid_configuration"

    def __init__(self, calls_per_hour: float = 1):
        self.limit = max(1, int(calls_per_hour))
        self._counters = _Counters()

    async def acquire(self) -> QuotaDecision:
        return self._counters.note(QuotaDecision(False, STATE_UNAVAILABLE))

    async def block(self, seconds: float) -> None:
        return None

    def snapshot(self) -> Dict[str, Any]:
        return {"mode": self.mode, "shared_across_workers": False,
                "limit_per_hour": self.limit, "used_in_window": None, "retry_in_s": 0,
                "retry_after_block": False, "last_state": self._counters.last_state,
                "last_error": f"{SHARED_QUOTA_ENV} is not one of on/off",
                "decisions": dict(self._counters.by_state)}


_ON = ("1", "true", "yes", "on")
_OFF = ("", "0", "false", "no", "off")


def shared_quota_setting() -> str:
    """"on", "off" (also when unset), or "invalid"."""
    value = os.getenv(SHARED_QUOTA_ENV, "").strip().lower()
    return "on" if value in _ON else "off" if value in _OFF else "invalid"


def build_quota_limiter(product: str, calls_per_hour: float, *, clock=time.monotonic):
    """The limiter this deployment is configured for: in memory unless
    USPS_SHARED_QUOTA is on. A value that is neither on nor off grants nothing."""
    setting = shared_quota_setting()
    if setting == "on":
        return PostgresQuotaLimiter(product, calls_per_hour, clock=clock)
    if setting == "invalid":
        logger.warning("%s is set to a value that is neither on nor off — no USPS "
                       "call will be made until it is corrected", SHARED_QUOTA_ENV)
        return RefusingQuotaLimiter(calls_per_hour)
    return QuotaLimiter(calls_per_hour, clock=clock)
