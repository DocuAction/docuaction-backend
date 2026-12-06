"""USPS call budget: the limiter interface and the in-memory limiter.

A limiter answers `await acquire()` with a `QuotaDecision` and never raises. A
caller makes an outbound USPS call only when `decision.granted` is True. The
decision says WHY a call was refused, so a block USPS imposed (`Retry-After`)
is not reported as our own budget being spent (review finding S-11), and a
limiter that could not answer is its own state: the caller then makes no call.

`QuotaLimiter` counts in memory, in ONE process. With N workers or instances
the real rate is N times the budget, and a restart forgets it (finding S-07).
"""

from __future__ import annotations

import math
import os
import time
from collections import deque
from typing import Any, Dict, NamedTuple, Optional

# https://devs.usps.com/getting-started: the default API product gives OAuth,
# Addresses and others "each with a quota of 60 calls per hour". The
# application's actual quota must be confirmed with USPS before operational
# use; set USPS_CALLS_PER_HOUR to the approved number.
DEFAULT_CALLS_PER_HOUR = 60.0
QUOTA_WINDOW_S = 3600.0

#: The products USPS counts separately. Also the primary keys of the table.
PRODUCT_ADDRESSES = "addresses"
PRODUCT_OAUTH = "oauth"

#: Decision states. Counts and states are all this module ever reports.
STATE_GRANTED = "granted"
STATE_BUDGET_USED = "budget_used"              # our own approved limit is spent
STATE_RETRY_AFTER = "retry_after_block"        # USPS told us to stay away until a time
STATE_UNAVAILABLE = "limiter_unavailable"      # the limiter gave no answer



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


def shared_quota_enabled() -> bool:
    return os.getenv(SHARED_QUOTA_ENV, "").strip().lower() in ("1", "true", "yes", "on")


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

    ONE PROCESS ONLY."""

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
