"""USPS APIs v3 client — OAuth 2.0, address standardization, circuit breaker.

This is the modern USPS platform (`apis.usps.com`, OAuth 2.0 client-credentials),
NOT the legacy Web Tools XML endpoint that `usps_connector.py` calls. The two
coexist deliberately: the legacy connector is wired into existing code paths and
keyed on `USPS_API_USER_ID`, this one is keyed on `USPS_CLIENT_ID` /
`USPS_CLIENT_SECRET`, and neither is required for the system to work.

Nothing here is load-bearing. Without credentials every entry point reports
itself unavailable and callers fall back to code-only normalization
(`address_normalizer`), which needs no key, no network, and no quota. That is the
same contract the legacy connector honours, and it is what lets this ship before
anyone has registered for a key.

The failure modes this guards against, in order of how much damage they do:

  - A hung or flapping USPS breaks address checks for every verification run.
    Hence the circuit breaker: five consecutive failures and we stop calling for
    five minutes, falling back to code normalization rather than paying the
    timeout on every entity.
  - A leaked bearer token in a log file is a credential disclosure in a system
    under FedRAMP-style review. Hence `_safe_log`, and hence tokens never being
    passed to a log call anywhere in this module.
  - A retry storm against a rate-limited endpoint turns a slow period into an
    outage. Hence bounded retries with exponential backoff, and no retry at all
    on the statuses that will never succeed on repeat (400, 401, 404).

Never raises to the caller. Every failure path returns a `USPSAddressResult` with
`available=False` and a reason, so an address check cannot break a review.
"""

from __future__ import annotations

import asyncio
import contextvars
import email.utils
import logging
import math
import os
import random
import re
import time
import uuid
from datetime import timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx
from pydantic import BaseModel, Field

from app.tefca_registry.usps_quota import (  # noqa: F401 — re-exported names
    DEFAULT_CALLS_PER_HOUR, PRODUCT_ADDRESSES, PRODUCT_OAUTH, QUOTA_WINDOW_S,
    RETRY_AFTER_BLOCK_MAX_S,
    STATE_BUDGET_USED, STATE_RETRY_AFTER, STATE_UNAVAILABLE,
    QuotaDecision, QuotaLimiter, _env_float, build_quota_limiter)

logger = logging.getLogger("docuaction.tefca.usps_v3")

# httpx logs every request as `HTTP Request: GET <full url> "200 OK"` at INFO.
# The USPS v3 address API takes the street address as a QUERY PARAMETER, so that
# line puts a full street address into the application log — PII this module
# takes care never to log itself. Raising httpx's own level to WARNING is the
# only place that can be stopped, since the URL is built by httpx internals.
# Errors and warnings from httpx still come through.
logging.getLogger("httpx").setLevel(logging.WARNING)

# ── Endpoints (REFINEMENT 1) ─────────────────────────────────────────────────
# Every USPS path in this module comes from here. A URL built inline in a method
# is a URL that does not get updated when the API version moves.
OAUTH_ENDPOINT = "/oauth2/v3/token"
ADDRESS_ENDPOINT = "/addresses/v3/address"

BASE_URLS = {
    "production": "https://apis.usps.com",
    "testing": "https://apis-tem.usps.com",
}

# Retryable = the server said "not now". Everything else is a request that will
# fail identically on repeat, and retrying it only spends quota and latency.
RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_RETRIES = 3


# BOUNDED EXPONENTIAL BACKOFF WITH JITTER (2026-12-05). The un-jittered
# ceilings double from BACKOFF_BASE_S and never exceed BACKOFF_MAX_S; each real
# wait is drawn from [ceiling/2, ceiling] so many workers that failed together
# do not retry together. BACKOFF_SCHEDULE keeps the ceilings for reference.
BACKOFF_BASE_S = 1.0
BACKOFF_MAX_S = 8.0
BACKOFF_SCHEDULE = tuple(min(BACKOFF_MAX_S, BACKOFF_BASE_S * 2 ** i)
                         for i in range(MAX_RETRIES))

# A `Retry-After` up to this long is honoured in place of the backoff. A longer
# one is not waited out inside a request: the call returns at once and no
# address call is made again until the time USPS gave has passed.
RETRY_AFTER_MAX_S = _env_float("USPS_RETRY_AFTER_MAX_S", 30.0)
# Total time one address check may spend ASLEEP across all of its retries
# (review finding S-10). The default is 8 s: the three jittered backoffs (at
# most 1 + 2 + 4 s) still fit, and it is close to the 7 s this client slept
# before `Retry-After` was honoured. USPS_MAX_TOTAL_WAIT_S changes it; 0 means
# never sleep in a request (so never retry); it is never more than
# MAX_TOTAL_WAIT_CEILING_S. A `Retry-After` that does not fit is not waited
# out: the call returns and later calls are refused until the time USPS gave.
# This bounds SLEEPING only. Each HTTP attempt can still take the timeout
# (USPS_TIMEOUT_S, 10 s) - see the worst case in `_request_with_retries`.
MAX_TOTAL_WAIT_S = 8.0
MAX_TOTAL_WAIT_CEILING_S = 30.0

# OVERALL DEADLINE for one address check (review finding S-10, 2026-12-06).
# Everything a check does - the limiter, the token request, every address
# attempt and every wait between them - must finish inside this many seconds.
# Without it the worst case was one 10 s token request, four 10 s address
# attempts and 8 s asleep: 58 s (68 s with the shared limiter on), inside a
# request. The default allows one token request and one address attempt to
# each run to their full HTTP timeout. USPS_CHECK_DEADLINE_S changes it,
# between CHECK_DEADLINE_MIN_S and CHECK_DEADLINE_MAX_S. A check that runs out
# of time is `available=False`, failure kind `deadline_exceeded`: no answer
# from USPS, never a finding about the address.
CHECK_DEADLINE_S = 20.0
CHECK_DEADLINE_MIN_S = 1.0
CHECK_DEADLINE_MAX_S = 120.0

# QUOTA (2026-12-05). The budget, its window and the limiters are in
# `usps_quota`. Calls beyond the budget are refused at once, never queued or
# slept on.

CIRCUIT_FAILURE_THRESHOLD = 5
CIRCUIT_COOLDOWN_S = 300.0

# Refreshed this far before actual expiry, so a token cannot expire mid-flight
# between the check and the request that uses it.
TOKEN_REFRESH_MARGIN_S = 60.0

DEFAULT_TIMEOUT_S = float(os.getenv("USPS_TIMEOUT_S", "10"))

# AUTHORIZATION FAILURES ARE NOT RETRIED (2026-11-13).
# When the token endpoint rejects the configured Consumer Key / Secret it will
# reject them again on the next call: only a configuration change fixes it.
# Before this, every address check asked for a token again (until the circuit
# breaker opened, and again after each cooldown). Now a rejection is remembered
# for this long and calls inside the window fail at once, with no network call
# and a result that says credentials were rejected. A restart (which is what a
# settings change causes) or `reset_usps_client()` clears it immediately.
AUTH_FAILURE_HOLD_S = 900.0

#: Why an address check has no USPS answer. Carried on the result so a caller
#: can tell a deployment fact from an outage - none of these is a finding
#: about the address, and none of them is ever reported as method "usps_api".
FAILURE_NOT_CONFIGURED = "not_configured"
FAILURE_CREDENTIALS_REJECTED = "credentials_rejected"   # token endpoint: 401 invalid_client
FAILURE_NOT_ENTITLED = "not_entitled"                   # address endpoint: 403
FAILURE_RATE_LIMITED = "rate_limited"                   # 429 after the bounded retries
FAILURE_INVALID_REQUEST = "invalid_request"             # 400 / 404: USPS could not use the input
FAILURE_CIRCUIT_OPEN = "circuit_open"
FAILURE_UPSTREAM = "upstream_error"                     # 5xx, bad body, network, timeout
FAILURE_QUOTA_DEFERRED = "quota_deferred"               # our hourly budget is spent; no call made
FAILURE_RETRY_AFTER_BLOCK = "retry_after_block"         # USPS said when to come back; no call made (S-11)
FAILURE_QUOTA_UNAVAILABLE = "quota_unavailable"         # the call limiter gave no answer; no call made
FAILURE_DEADLINE_EXCEEDED = "deadline_exceeded"         # the whole check ran out of time (S-10)

#: Refusals that are OUR side declining to call. None of them says anything
#: about USPS's health, so none is charged to the circuit breaker.
_NO_CALL_MADE = frozenset({FAILURE_QUOTA_DEFERRED, FAILURE_RETRY_AFTER_BLOCK,
                           FAILURE_QUOTA_UNAVAILABLE})


def _refusal_kind(decision: QuotaDecision) -> str:
    """The failure kind for a limiter decision that did not grant a call. A
    state this module does not know is treated as no answer (fail closed)."""
    return {STATE_BUDGET_USED: FAILURE_QUOTA_DEFERRED,
            STATE_RETRY_AFTER: FAILURE_RETRY_AFTER_BLOCK}.get(
                decision.state, FAILURE_QUOTA_UNAVAILABLE)
FAILURE_TOKEN_INVALID = "token_response_invalid"        # 200 from the token endpoint we cannot use


# ── Models (REFINEMENT 8) ────────────────────────────────────────────────────

class USPSAddressResult(BaseModel):
    """One address standardization attempt.

    `available` answers "did USPS give us an answer", which is a different
    question from "is this address good". A non-deliverable address that USPS
    confirmed is available=True, is_deliverable=False. An address we never got to
    ask about is available=False. Collapsing those two would let an outage read
    as a registry full of bad addresses.
    """
    available: bool
    method: str  # "usps_api" | "usps_not_configured" | "usps_error"
    standardized_street: Optional[str] = None
    standardized_city: Optional[str] = None
    standardized_state: Optional[str] = None
    zip5: Optional[str] = None
    zip4: Optional[str] = None
    dpv_confirmed: bool = False
    is_deliverable: bool = False
    corrections: List[str] = Field(default_factory=list)
    error: Optional[str] = None
    #: One of the FAILURE_* values when `available` is False; None otherwise.
    failure_kind: Optional[str] = None
    latency_ms: Optional[float] = None


class AddressMatch(BaseModel):
    """Result of comparing a submitted address against a registry address.

    NOTE: `address_normalizer.AddressMatch` is a different, older dataclass with
    different field names, still used by `entity_resolver`. This one is what the
    three-layer comparison returns. Import one or the other explicitly; do not
    assume a bare `AddressMatch` is this class.
    """
    match: bool
    confidence: float
    method: str
    usps_zip4_match: Optional[bool] = None
    dpv_confirmed: Optional[bool] = None
    submitted_normalized: Optional[str] = None
    registry_normalized: Optional[str] = None


# ── Metrics (REFINEMENT 7) ───────────────────────────────────────────────────

class USPSMetrics:
    """Counters for Azure Monitor. Rates are derived, never stored.

    Storing a rate means two numbers that can disagree; deriving it means the
    rate cannot drift from the counts it summarises.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.requests_total = 0
        self.errors_total = 0
        self.latency_total_ms = 0.0
        self.dpv_confirmed_total = 0
        self.zip4_returned_total = 0
        self.fallback_total = 0
        self.attempts_total = 0

    def record_attempt(self) -> None:
        """One call into the client, whether or not it reached USPS.

        The denominator for fallback_rate. Counting only requests that reached
        USPS would make the rate undefined exactly when it matters most — when
        the circuit is open and nothing is reaching USPS at all.
        """
        self.attempts_total += 1

    def record_request(self, *, latency_ms: float, dpv: bool, zip4: bool) -> None:
        self.requests_total += 1
        self.latency_total_ms += latency_ms
        if dpv:
            self.dpv_confirmed_total += 1
        if zip4:
            self.zip4_returned_total += 1

    def record_error(self) -> None:
        self.errors_total += 1

    def record_fallback(self) -> None:
        self.fallback_total += 1

    @staticmethod
    def _rate(numerator: int, denominator: int) -> float:
        return round(numerator / denominator, 4) if denominator else 0.0

    def snapshot(self, circuit_status: str) -> Dict[str, Any]:
        return {
            "usps_requests_total": self.requests_total,
            "usps_latency_avg_ms": (
                round(self.latency_total_ms / self.requests_total, 2)
                if self.requests_total else 0.0),
            "usps_errors_total": self.errors_total,
            "usps_dpv_success_rate": self._rate(self.dpv_confirmed_total,
                                                self.requests_total),
            "usps_zip4_success_rate": self._rate(self.zip4_returned_total,
                                                 self.requests_total),
            "usps_fallback_rate": self._rate(self.fallback_total,
                                             self.attempts_total),
            "usps_circuit_breaker_status": circuit_status,
        }


# ── Circuit breaker (REFINEMENT 6) ───────────────────────────────────────────

class CircuitBreaker:
    """Closed → (5 consecutive failures) → open → (5 min) → half-open → …

    Half-open lets exactly one request through. Letting the whole backlog through
    at the moment the cooldown expires is how a struggling upstream gets knocked
    over a second time by the client that was supposed to be protecting it.
    """

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"

    def __init__(self, *, threshold: int = CIRCUIT_FAILURE_THRESHOLD,
                 cooldown_s: float = CIRCUIT_COOLDOWN_S, clock=time.monotonic):
        self.threshold = threshold
        self.cooldown_s = cooldown_s
        self._clock = clock
        self.consecutive_failures = 0
        self.opened_at: Optional[float] = None
        self._half_open = False
        self._probe_token = 0      # identifies the probe that is out, if any

    @property
    def status(self) -> str:
        """What /health reports. Externally there are two states that matter —
        calls are flowing or they are not — so half-open reports as open until a
        probe actually succeeds."""
        if self.opened_at is None:
            return self.CLOSED
        return self.OPEN

    def is_open(self) -> bool:
        """Read-only "should callers bother". Unlike `allows_request` this does
        NOT consume the half-open probe slot, so a caller can check whether to
        route around USPS without silently spending the one probe that decides
        whether the circuit closes."""
        if self.opened_at is None:
            return False
        return self._clock() - self.opened_at < self.cooldown_s

    def acquire_request(self) -> tuple:
        """`(allowed, probe)`. `probe` is None unless this call took the one
        half-open probe; then it is the token to hand to `release_probe`."""
        if self.opened_at is None:
            return True, None
        if self._clock() - self.opened_at < self.cooldown_s:
            return False, None
        if self._half_open:
            # A probe is already out. Everyone else keeps falling back.
            return False, None
        self._half_open = True
        self._probe_token += 1
        logger.info("USPS circuit breaker half-open — probing with one request")
        return True, self._probe_token

    def allows_request(self) -> bool:
        return self.acquire_request()[0]

    def release_probe(self, probe) -> None:
        """Give the half-open probe slot back without a verdict. For a probe
        that never reached the address endpoint (the token request was refused,
        the call was cancelled): it says nothing about USPS's health, but
        leaving the slot taken would make `allows_request` refuse every later
        call until restart.

        Only the call that took the probe may give it back: `probe` is the
        token from `acquire_request`. None (the call held no probe) and a token
        from an earlier probe do nothing, so a call that began before the
        circuit opened cannot free a probe another call is still using."""
        if probe is not None and self._half_open and probe == self._probe_token:
            self._half_open = False

    def record_success(self) -> None:
        was_open = self.opened_at is not None
        self.consecutive_failures = 0
        self.opened_at = None
        self._half_open = False
        if was_open:
            logger.info("USPS circuit breaker closed — upstream recovered")

    def record_failure(self) -> None:
        if self._half_open:
            # The probe failed. Serve another full cooldown rather than
            # re-probing on the very next call.
            self._half_open = False
            self.opened_at = self._clock()
            logger.warning("USPS circuit breaker probe failed — reopening for %.0fs",
                           self.cooldown_s)
            return
        self.consecutive_failures += 1
        if self.consecutive_failures >= self.threshold and self.opened_at is None:
            self.opened_at = self._clock()
            logger.warning(
                "USPS circuit breaker open — falling back (%d consecutive failures, "
                "retrying in %.0fs)", self.consecutive_failures, self.cooldown_s)


# ── Retry-After (2026-12-05) ─────────────────────────────────────────────────

#: Set by `standardize` for one check; a request actually sent appends to it.
_SENT: contextvars.ContextVar[Optional[list]] = contextvars.ContextVar("usps_sent", default=None)


def _mark_sent() -> None:
    sent = _SENT.get()
    if sent is not None:
        sent.append(True)


def _retry_after_seconds(value: Optional[str], *, now: float) -> Optional[float]:
    """A `Retry-After` header as seconds from `now` (a wall-clock timestamp).

    Both RFC 9110 forms: delay-seconds ("120") and an HTTP-date ("Wed, 21 Oct
    2026 07:28:00 GMT"). None when absent or unreadable - the caller then uses
    its own backoff. A date in the past is 0."""
    if not value or not value.strip():
        return None
    text = value.strip()
    # Plain ASCII digits only: float() would also read "1e0" or full-width digits.
    if re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", text):
        seconds = float(text)
    else:
        try:
            when = email.utils.parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
        if when is None:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = when.timestamp() - now
    if not math.isfinite(seconds):
        return None
    return max(0.0, seconds)


def _equal_jitter(ceiling: float) -> float:
    return random.uniform(ceiling / 2.0, ceiling)


# ── Safe logging (REFINEMENT 5) ──────────────────────────────────────────────

_NEVER_LOG = ("token", "access_token", "client_secret", "authorization", "secret")


def _safe_log(level: int, message: str, **fields: Any) -> None:
    """Log structured fields with the credential-bearing ones removed.

    The filter is a backstop, not the control. Nothing in this module passes a
    token to a log call in the first place; this exists so that a future edit
    that does gets caught rather than shipped. Street addresses are dropped for
    the same reason PII is minimised everywhere else in the registry — city and
    state are enough to trace a request.
    """
    safe = {k: v for k, v in fields.items()
            if not any(banned in k.lower() for banned in _NEVER_LOG)}
    logger.log(level, "%s %s", message,
               " ".join(f"{k}={v}" for k, v in safe.items() if v is not None))


def _significant(text: str):
    """(characters, their positions in `text`) with everything that cannot be
    part of a credential's identity left out: white space and every
    non-printable character (control, format, zero-width, line separators)."""
    chars, positions = [], []
    for index, ch in enumerate(text):
        if ch.isspace() or not ch.isprintable():
            continue
        lowered = ch.lower()
        chars.append(lowered if len(lowered) == 1 else ch)
        positions.append(index)
    return "".join(chars), positions


def _scrub_credentials(text: str, secrets) -> str:
    """`text` with every echo of a configured credential replaced.

    The comparison ignores what an upstream message can put INSIDE an echoed
    value without changing it for a reader: white space, control and
    zero-width characters, and letter case. Replacing the exact string first
    and dropping control characters afterwards missed `client-<newline>secret`
    and then rebuilt the complete secret when the newline was dropped (review
    finding 2026-11-14). A percent-encoded echo is decoded first. The whole
    span is replaced, including the characters inserted in it.

    EVERY echo is replaced, in one pass over the text as received: all
    occurrences of every credential are located first (overlapping ones too),
    the spans are merged, and the result is assembled once. Nothing that was
    inserted is scanned again, so a credential that happens to be a piece of
    the marker can neither stop the pass early (the earlier loop did, and left
    the second echo of `redact` in place) nor keep it going. The marker is
    chosen so that it does not itself spell a configured credential."""
    from urllib.parse import unquote

    wanted = [_significant(s)[0] for s in secrets if s]
    wanted = sorted({w for w in wanted if w}, key=len, reverse=True)
    if not wanted:
        return text
    decoded = unquote(text)
    if decoded != text and any(w in _significant(decoded)[0] for w in wanted):
        text = decoded

    flat, positions = _significant(text)
    spans = []                                   # [start, end) in `text`
    for needle in wanted:
        at = flat.find(needle)
        while at >= 0:
            spans.append((positions[at], positions[at + len(needle) - 1] + 1))
            at = flat.find(needle, at + 1)       # +1: overlapping echoes are found too
    if not spans:
        return text
    spans.sort()
    merged = [list(spans[0])]
    for start, end in spans[1:]:
        if start <= merged[-1][1]:               # overlapping or touching: one span
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])

    def assembled(marker: str) -> str:
        pieces, cursor = [], 0
        for start, end in merged:
            pieces.append(text[cursor:start])
            pieces.append(marker)
            cursor = end
        pieces.append(text[cursor:])
        return "".join(pieces)

    def spells_one(candidate: str) -> bool:
        squeezed = _significant(candidate)[0]
        return any(w in squeezed for w in wanted)

    # The first marker with which the RESULT spells no credential - neither the
    # marker by itself nor the marker together with the text beside it.
    for marker in _REDACTION_MARKERS:
        result = assembled(marker)
        if not spells_one(result):
            return result
    # No marker works: the spans are removed outright. What stood on either side
    # of one can then touch and spell a credential again; if it does, nothing of
    # this text is safe to show and it is withheld whole (fail closed - the
    # earlier repeat-until-shorter loop could give up and return the credential;
    # review finding 2026-11-14).
    result = assembled("")
    return "" if spells_one(result) else result


#: What stands in for a removed credential, first one that does not itself
#: contain a configured credential. Purely a display choice.
_REDACTION_MARKERS = ("[redacted]", "[removed]", "[withheld]", "[***]", "***", "#")


# ── Client ───────────────────────────────────────────────────────────────────

class USPSClient:
    """USPS APIs v3 client. Safe to construct with no credentials."""

    def __init__(self, *, client_id: Optional[str] = None,
                 client_secret: Optional[str] = None,
                 environment: Optional[str] = None,
                 timeout_s: float = DEFAULT_TIMEOUT_S,
                 transport: Optional[httpx.AsyncBaseTransport] = None,
                 clock=time.monotonic,
                 calls_per_hour: Optional[float] = None,
                 wallclock=time.time,
                 max_total_wait_s: Optional[float] = None,
                 check_deadline_s: Optional[float] = None,
                 address_quota=None, token_quota=None):
        # Read at construction, not at import, so adding the App Service settings
        # and restarting is enough to activate this — no code change, which is
        # the whole point of shipping it unconfigured.
        self.client_id = (client_id if client_id is not None
                          else os.getenv("USPS_CLIENT_ID", "")).strip()
        self.client_secret = (client_secret if client_secret is not None
                              else os.getenv("USPS_CLIENT_SECRET", "")).strip()
        env = (environment if environment is not None
               else os.getenv("USPS_ENV", "production")).strip().lower()
        if env not in BASE_URLS:
            logger.warning("USPS_ENV=%r not recognised — using production", env)
            env = "production"
        self.environment = env
        self.base_url = BASE_URLS[env]

        self.metrics = USPSMetrics()
        self.circuit = CircuitBreaker(clock=clock)
        self._clock = clock

        # REFINEMENT 2 — ONE client, connection-pooled, for the process. A client
        # per request throws away the pool and re-does the TLS handshake every
        # time, which on a 383-entity sample is 383 handshakes.
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout_s,
            transport=transport,
            headers={"Accept": "application/json"},
        )

        self._token: Optional[str] = None
        self._token_expires_at: float = 0.0
        self._token_lock = asyncio.Lock()
        self._auth_failed = False
        #: What USPS said when it rejected the credentials (its error code and
        #: description - never the credentials), and until when not to ask again.
        self._auth_error: Optional[Dict[str, Any]] = None
        self._auth_hold_until: float = 0.0

        # One budget per USPS API product: the token endpoint (OAuth) and the
        # address endpoint (Addresses) each have their own quota.
        budget = (calls_per_hour if calls_per_hour is not None
                  else _env_float("USPS_CALLS_PER_HOUR", DEFAULT_CALLS_PER_HOUR))
        # In memory (this process only) unless USPS_SHARED_QUOTA is on; then
        # one budget for every worker on this database. See `usps_quota`.
        self.address_quota = (address_quota if address_quota is not None else
                              build_quota_limiter(PRODUCT_ADDRESSES, budget, clock=clock))
        self.token_quota = (token_quota if token_quota is not None else
                            build_quota_limiter(PRODUCT_OAUTH, budget, clock=clock))
        if max_total_wait_s is None:
            max_total_wait_s = _env_float("USPS_MAX_TOTAL_WAIT_S", MAX_TOTAL_WAIT_S,
                                          allow_zero=True)
        self.max_total_wait_s = min(max(0.0, max_total_wait_s), MAX_TOTAL_WAIT_CEILING_S)
        if check_deadline_s is None:
            check_deadline_s = _env_float("USPS_CHECK_DEADLINE_S", CHECK_DEADLINE_S)
        self.check_deadline_s = min(max(CHECK_DEADLINE_MIN_S, check_deadline_s),
                                    CHECK_DEADLINE_MAX_S)
        # Retry-After dates are wall-clock; everything else here is monotonic.
        self._wallclock = wallclock

        # Injectable so tests exercise the backoff schedule without sleeping
        # through it. Retry timing is behaviour worth testing; 7 real seconds of
        # it per test is not. `_jitter` maps a backoff ceiling to the real wait.
        self._sleep = asyncio.sleep
        self._jitter = _equal_jitter

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret)

    async def aclose(self) -> None:
        """Close the pooled connections. Call on application shutdown."""
        await self._http.aclose()

    # ── Token handling (REFINEMENT 4) ────────────────────────────────────────

    def _token_valid(self) -> bool:
        return bool(self._token) and self._clock() < self._token_expires_at

    def _clear_token(self) -> None:
        self._token = None
        self._token_expires_at = 0.0

    async def _get_token(self) -> Optional[str]:
        """Cached client-credentials token, or None. See `_token_or_failure`."""
        token, _ = await self._token_or_failure()
        return token

    async def _token_or_failure(self) -> Tuple[Optional[str], Optional[str]]:
        token, failure, _ = await self._token_or_refusal()
        return token, failure

    async def _token_or_refusal(self) -> Tuple[Optional[str], Optional[str],
                                               Optional[QuotaDecision]]:
        """(token, None, None), or (None, the FAILURE_* kind saying why there is
        none, the limiter's decision when it was the limiter that refused).

        Cached, fetched on demand. The lock keeps a burst of concurrent
        verifications from firing N token requests at once when the cache is
        cold — USPS counts those. Never raises: a token response that cannot be
        used (not an object, no token, an unreadable `expires_in`) is a
        `token_response_invalid` result (review finding F-10, 2026-12-05).
        """
        if self._token_valid():
            return self._token, None, None
        if self._auth_on_hold():           # known-bad credentials: do not ask again yet
            return None, FAILURE_CREDENTIALS_REJECTED, None
        async with self._token_lock:
            if self._token_valid():        # another waiter refreshed it
                return self._token, None, None
            if self._auth_on_hold():       # another waiter was just rejected
                return None, FAILURE_CREDENTIALS_REJECTED, None
            decision = await self._acquire(self.token_quota)
            if not decision.granted:
                _safe_log(logging.INFO, "USPS token request not made",
                          endpoint=OAUTH_ENDPOINT, limiter_state=decision.state,
                          retry_in_s=round(decision.retry_in_s))
                return None, _refusal_kind(decision), decision
            started = time.perf_counter()
            request_id = uuid.uuid4().hex[:12]
            try:
                _mark_sent()
                resp = await self._http.post(
                    OAUTH_ENDPOINT,
                    json={"grant_type": "client_credentials",
                          "client_id": self.client_id,
                          "client_secret": self.client_secret},
                )
            except Exception as e:  # noqa: BLE001 — never raise into a review
                _safe_log(logging.WARNING, "USPS token request failed",
                          request_id=request_id, endpoint=OAUTH_ENDPOINT,
                          error=type(e).__name__)
                return None, FAILURE_UPSTREAM, None

            latency_ms = (time.perf_counter() - started) * 1000
            if resp.status_code != 200:
                # 401 here means the credentials themselves are wrong. That is a
                # configuration fault, not a transient one, and it is worth
                # surfacing on /health rather than burying in a retry count.
                usps_code, usps_error, usps_description = self._oauth_error(resp)
                kind = FAILURE_UPSTREAM
                if resp.status_code == 401 or usps_code == "invalid_client":
                    kind = FAILURE_CREDENTIALS_REJECTED
                    self._auth_failed = True
                    self._auth_error = {
                        "http_status": resp.status_code,
                        "usps_error": usps_error,
                        "usps_description": usps_description,
                        "endpoint": OAUTH_ENDPOINT,
                        "environment": self.environment,
                    }
                    self._auth_hold_until = self._clock() + AUTH_FAILURE_HOLD_S
                elif resp.status_code == 429:
                    kind = FAILURE_RATE_LIMITED
                    retry_after = _retry_after_seconds(
                        resp.headers.get("Retry-After"), now=self._wallclock())
                    if retry_after:
                        await self._block(self.token_quota, retry_after)
                _safe_log(logging.WARNING, "USPS token rejected",
                          request_id=request_id, endpoint=OAUTH_ENDPOINT,
                          http_status=resp.status_code,
                          usps_error=usps_error, usps_description=usps_description,
                          latency_ms=round(latency_ms, 1))
                return None, kind, None

            try:
                payload = resp.json()
            except Exception:  # noqa: BLE001
                payload = None
            token = payload.get("access_token") if isinstance(payload, dict) else None
            expires_in = self._expires_in(payload) if token else None
            if not token or not isinstance(token, str) or expires_in is None:
                _safe_log(logging.WARNING, "USPS token response could not be used",
                          request_id=request_id, endpoint=OAUTH_ENDPOINT,
                          body_type=type(payload).__name__,
                          has_access_token=bool(token))
                return None, FAILURE_TOKEN_INVALID, None

            self._token = token
            self._token_expires_at = self._clock() + max(
                0.0, expires_in - TOKEN_REFRESH_MARGIN_S)
            self._auth_failed = False
            self._auth_error = None
            self._auth_hold_until = 0.0
            _safe_log(logging.INFO, "USPS token acquired",
                      request_id=request_id, endpoint=OAUTH_ENDPOINT,
                      http_status=200, latency_ms=round(latency_ms, 1))
            return self._token, None, None

    @staticmethod
    def _expires_in(payload: Dict[str, Any]) -> Optional[float]:
        """Seconds the token lives, or None when the value cannot be read.
        Absent, null, empty or 0 keep the earlier default of 3600 s; a string
        number is accepted (USPS's own example sends one)."""
        raw = payload.get("expires_in")
        # bool first: False == 0, so `False in (None, "", 0, "0")` is true and a
        # boolean was read as "absent" (review finding S-12).
        if isinstance(raw, bool):
            return None
        if raw in (None, "", 0, "0"):
            return 3600.0
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None
        return value if math.isfinite(value) and value > 0 else None

    def _auth_on_hold(self) -> bool:
        return self._auth_failed and self._clock() < self._auth_hold_until

    def _oauth_error(self, resp: httpx.Response):
        """(code, error, description) from a rejected token request: USPS's own
        error code for classification, and its error and description as they
        may be shown. ALWAYS three values - (None, None, None) when the body is
        not JSON or not a JSON object; returning two there made the caller's
        unpacking raise (review finding 2026-11-14). RFC 6749 error bodies name
        the failure and do not echo the credentials - but the text is
        upstream's, so the configured key and secret are removed from it
        anyway, control characters are dropped, and it is cut short."""
        try:
            body = resp.json()
        except Exception:  # noqa: BLE001
            return None, None, None
        if not isinstance(body, dict):
            return None, None, None
        error = body.get("error")
        description = body.get("error_description")
        secrets = (self.client_secret, self.client_id)

        def clean(value, limit):
            if not value:
                return None
            text = _scrub_credentials(str(value), secrets)
            return "".join(ch for ch in text if ch.isprintable())[:limit]

        # The CODE is compared as USPS sent it; only what is shown is scrubbed.
        # Scrubbing first turned `invalid_client` into `invalid_[redacted]` for a
        # key that happens to be a word of the code, and the rejection was then
        # not recognised (review finding 2026-11-14). The code is never stored
        # or logged from here - callers keep the two scrubbed values.
        code = error.strip().lower() if isinstance(error, str) else None
        return code, clean(error, 60), clean(description, 200)

    def _credentials_rejected(self) -> USPSAddressResult:
        detail = (self._auth_error or {}).get("usps_error") or "authentication failed"
        return USPSAddressResult(
            available=False, method="usps_error",
            failure_kind=FAILURE_CREDENTIALS_REJECTED,
            error=(f"USPS rejected this deployment's credentials ({detail}). No address "
                   f"check was made; this is a configuration fact, not a finding about "
                   f"the address."))

    # ── Call limiter ─────────────────────────────────────────────────────────

    @staticmethod
    async def _acquire(quota) -> QuotaDecision:
        """The limiter's decision. A limiter is not supposed to raise; if one
        does, that is no answer, and no answer means no call (fail closed)."""
        try:
            decision = await quota.acquire()
        except Exception as exc:  # noqa: BLE001
            _safe_log(logging.WARNING, "USPS call limiter failed — not calling",
                      error=type(exc).__name__)
            return QuotaDecision(False, STATE_UNAVAILABLE)
        if not isinstance(decision, QuotaDecision):
            return QuotaDecision(False, STATE_UNAVAILABLE)
        return decision

    @staticmethod
    async def _block(quota, seconds: float) -> None:
        """Record that USPS said to stay away for `seconds` (never more than
        RETRY_AFTER_BLOCK_MAX_S)."""
        try:
            await quota.block(min(max(0.0, seconds), RETRY_AFTER_BLOCK_MAX_S))
        except Exception as exc:  # noqa: BLE001
            _safe_log(logging.WARNING, "USPS Retry-After block not recorded",
                      error=type(exc).__name__)

    # ── Request execution (REFINEMENTS 3 + 4) ────────────────────────────────

    def _backoff(self, attempt: int) -> float:
        """The wait before retry number `attempt + 1`: a jittered draw below the
        doubling ceiling, never above BACKOFF_MAX_S."""
        ceiling = min(BACKOFF_MAX_S, BACKOFF_BASE_S * 2 ** attempt)
        return min(ceiling, max(0.0, self._jitter(ceiling)))

    async def _request_with_retries(
            self, params: Dict[str, str], *,
            request_id: str, deadline_at: Optional[float] = None) -> Tuple[Optional[httpx.Response], Optional[str],
                                      Optional[QuotaDecision]]:
        """GET the address endpoint, retrying only what is worth retrying.

        Returns (response, None, None) for any status, or (None, FAILURE_*
        kind, the limiter's decision if it was the limiter that refused) when no
        response could be had: no token, the limiter did not grant a call, or
        the request failed on every attempt. A 4xx comes back as a response —
        the caller needs the status to decide what to report.

        Waits are bounded three ways: at most MAX_RETRIES retries, each wait at
        most BACKOFF_MAX_S (or a `Retry-After` up to RETRY_AFTER_MAX_S), and at
        most `max_total_wait_s` asleep in total. A longer `Retry-After` is not
        waited out here; it is recorded so later calls are refused until then.

        The sleep cap does not shorten the HTTP timeouts: without a deadline
        the worst case is one token request and four address attempts at up to
        10 s each plus 8 s asleep, 58 s (68 s with the shared limiter on, at up
        to 2 s for each of five limiter calls). `deadline_at` (on this client's
        clock) is what bounds the whole: no attempt is started once it has
        passed, and no wait is started that would end after it. The caller
        (`standardize`) also cancels this coroutine at the deadline, so an
        attempt already in flight cannot run past it either.
        """
        attempt = 0
        refreshed_once = False
        waited = 0.0

        def fits(delay: float) -> bool:
            return deadline_at is None or self._clock() + delay <= deadline_at

        while True:
            if deadline_at is not None and self._clock() >= deadline_at:
                _safe_log(logging.WARNING, "USPS check out of time — not calling",
                          request_id=request_id, endpoint=ADDRESS_ENDPOINT,
                          attempts=attempt)
                return None, FAILURE_DEADLINE_EXCEEDED, None
            token, failure, decision = await self._token_or_refusal()
            if not token:
                return None, failure, decision
            decision = await self._acquire(self.address_quota)
            if not decision.granted:
                _safe_log(logging.INFO, "USPS address request not made",
                          request_id=request_id, endpoint=ADDRESS_ENDPOINT,
                          limiter_state=decision.state,
                          retry_in_s=round(decision.retry_in_s))
                return None, _refusal_kind(decision), decision
            try:
                _mark_sent()
                resp = await self._http.get(
                    ADDRESS_ENDPOINT, params=params,
                    headers={"Authorization": f"Bearer {token}"},
                )
            except Exception as e:  # noqa: BLE001
                delay = self._backoff(attempt)
                if (attempt < MAX_RETRIES and waited + delay <= self.max_total_wait_s
                        and fits(delay)):
                    await self._sleep(delay)
                    waited += delay
                    attempt += 1
                    continue
                _safe_log(logging.WARNING, "USPS address request failed",
                          request_id=request_id, endpoint=ADDRESS_ENDPOINT,
                          error=type(e).__name__, attempts=attempt + 1)
                return None, FAILURE_UPSTREAM, None

            # REFINEMENT 4 — a 401 on the address call means the token went stale
            # early. Clear, refetch, retry ONCE. A second 401 is a real auth
            # problem, and looping on it would hammer the token endpoint.
            if resp.status_code == 401 and not refreshed_once:
                refreshed_once = True
                self._clear_token()
                _safe_log(logging.INFO, "USPS returned 401 — refreshing token once",
                          request_id=request_id, endpoint=ADDRESS_ENDPOINT,
                          http_status=401)
                continue
            if resp.status_code == 401:
                self._auth_failed = True
                return resp, None, None

            if resp.status_code in RETRYABLE_STATUSES:
                retry_after = _retry_after_seconds(resp.headers.get("Retry-After"),
                                                   now=self._wallclock())
                if retry_after is not None and retry_after > RETRY_AFTER_MAX_S:
                    # USPS asked for longer than a request may wait. Do not wait,
                    # and do not call the address endpoint again until then.
                    await self._block(self.address_quota, retry_after)
                    _safe_log(logging.WARNING, "USPS asked to wait longer than allowed — not retrying",
                              request_id=request_id, endpoint=ADDRESS_ENDPOINT,
                              http_status=resp.status_code,
                              retry_after_s=round(retry_after))
                    return resp, None, None
                delay = retry_after if retry_after is not None else self._backoff(attempt)
                if (attempt < MAX_RETRIES and waited + delay <= self.max_total_wait_s
                        and fits(delay)):
                    _safe_log(logging.INFO, "USPS transient status — backing off",
                              request_id=request_id, endpoint=ADDRESS_ENDPOINT,
                              http_status=resp.status_code, retry_in_s=round(delay, 2),
                              from_retry_after=retry_after is not None,
                              attempt=attempt + 1)
                    # Other workers share the quota and must hear of the wait too.
                    publish = getattr(self.address_quota, "publish_block", None)
                    if retry_after and publish is not None:
                        await publish(retry_after)
                        if not fits(delay):
                            # Publishing used the time the wait needed. Report the
                            # reply USPS gave, not a deadline, and keep the block.
                            await self._block(self.address_quota, retry_after)
                            return resp, None, None
                    await self._sleep(delay)
                    waited += delay
                    attempt += 1
                    continue
                if retry_after:
                    await self._block(self.address_quota, retry_after)

            return resp, None, None

    # ── Public API ───────────────────────────────────────────────────────────

    async def standardize(self, street: str, *, city: str = "", state: str = "",
                          zip5: str = "", secondary: str = "") -> USPSAddressResult:
        """Standardize one address. Never raises."""
        self.metrics.record_attempt()

        if not self.configured:
            self.metrics.record_fallback()
            return USPSAddressResult(
                available=False, method="usps_not_configured",
                failure_kind=FAILURE_NOT_CONFIGURED,
                error="USPS_CLIENT_ID / USPS_CLIENT_SECRET not set")

        if not (street or "").strip():
            self.metrics.record_fallback()
            return USPSAddressResult(available=False, method="usps_error",
                                     failure_kind=FAILURE_INVALID_REQUEST,
                                     error="empty street address")

        # Known-bad credentials: say so at once. No network call, and no circuit
        # failure either - the breaker measures USPS's health, not our settings.
        if self._auth_on_hold():
            self.metrics.record_fallback()
            return self._credentials_rejected()

        # REFINEMENT 6 — refuse before spending a timeout, not after.
        allowed, probe = self.circuit.acquire_request()
        if not allowed:
            self.metrics.record_fallback()
            _safe_log(logging.INFO, "USPS circuit breaker open — falling back",
                      endpoint=ADDRESS_ENDPOINT, city=city, state=state)
            return USPSAddressResult(available=False, method="usps_error",
                                     failure_kind=FAILURE_CIRCUIT_OPEN,
                                     error="circuit breaker open")

        request_id = uuid.uuid4().hex[:12]
        params = {"streetAddress": street.strip()}
        if secondary:
            params["secondaryAddress"] = secondary.strip()
        if city:
            params["city"] = city.strip()
        if state:
            params["state"] = state.strip()
        if zip5:
            params["ZIPCode"] = zip5.strip()

        started = time.perf_counter()
        sent: list = []
        _SENT.set(sent)                 # wait_for's task copies this context
        try:
            resp, failure, refusal = await asyncio.wait_for(
                self._request_with_retries(
                    params, request_id=request_id,
                    deadline_at=self._clock() + self.check_deadline_s),
                timeout=self.check_deadline_s)
        except (asyncio.TimeoutError, TimeoutError):
            # Cancelled at the deadline, whatever it was doing. A limiter slot
            # already taken stays taken; a token request in flight stores nothing.
            resp, failure, refusal = None, FAILURE_DEADLINE_EXCEEDED, None
        except BaseException:
            # Cancelled from outside (asyncio.CancelledError), or anything else
            # that leaves here without an outcome recorded on the breaker. If
            # this call held the half-open probe, give the slot back: otherwise
            # every later call is refused as `circuit_open` until restart. It
            # is not a verdict on USPS, so the breaker is not charged either.
            self.circuit.release_probe(probe)
            raise
        latency_ms = (time.perf_counter() - started) * 1000

        if resp is None:
            if failure == FAILURE_CREDENTIALS_REJECTED or self._auth_on_hold():
                # The token request itself was just rejected.
                self.circuit.release_probe(probe)   # if this was the half-open probe, free the slot
                self.metrics.record_error()
                self.metrics.record_fallback()
                return self._credentials_rejected().model_copy(
                    update={"latency_ms": round(latency_ms, 2)})
            if failure in _NO_CALL_MADE:
                # We declined to call. That says nothing about USPS's health:
                # no circuit failure, and a half-open probe gets its slot back.
                self.circuit.release_probe(probe)
                self.metrics.record_fallback()
                retry_in = int(math.ceil(refusal.retry_in_s)) if refusal else 0
                when = f" (next call allowed in about {retry_in} s)" if retry_in else ""
                error = {
                    FAILURE_QUOTA_DEFERRED:
                        f"USPS call budget for this hour is used; no call was made{when}.",
                    FAILURE_RETRY_AFTER_BLOCK:
                        f"USPS asked this application to wait before calling again "
                        f"(Retry-After); no call was made{when}.",
                    FAILURE_QUOTA_UNAVAILABLE:
                        "The USPS call limiter could not be reached, so no USPS call "
                        "was made.",
                }[failure]
                return USPSAddressResult(
                    available=False, method="usps_error", failure_kind=failure,
                    error=f"{error} This is not a finding about the address.",
                    latency_ms=round(latency_ms, 2))
            if failure == FAILURE_DEADLINE_EXCEEDED and not sent:
                # Time ran out before anything was sent: nothing was learned
                # about USPS, so the breaker is not charged.
                self.circuit.release_probe(probe)
                self.metrics.record_fallback()
                return USPSAddressResult(
                    available=False, method="usps_error", failure_kind=failure,
                    error="The time allowed for this address check ran out before USPS "
                          "was called. This is not a finding about the address.",
                    latency_ms=round(latency_ms, 2))
            if failure == FAILURE_DEADLINE_EXCEEDED:
                return self._fail(
                    request_id, latency_ms, city, state,
                    f"USPS did not answer within the {self.check_deadline_s:g} s allowed "
                    f"for one address check. This is not a finding about the address.",
                    None, kind=FAILURE_DEADLINE_EXCEEDED)
            if failure == FAILURE_TOKEN_INVALID:
                return self._fail(request_id, latency_ms, city, state,
                                  "USPS token response could not be used", 200,
                                  kind=FAILURE_TOKEN_INVALID)
            if failure == FAILURE_RATE_LIMITED:
                return self._fail(request_id, latency_ms, city, state,
                                  "USPS token endpoint returned HTTP 429", 429,
                                  kind=FAILURE_RATE_LIMITED)
            return self._fail(request_id, latency_ms, city, state,
                              "request could not be completed", None)

        if resp.status_code != 200:
            kind = {401: FAILURE_CREDENTIALS_REJECTED, 403: FAILURE_NOT_ENTITLED,
                    429: FAILURE_RATE_LIMITED, 400: FAILURE_INVALID_REQUEST,
                    404: FAILURE_INVALID_REQUEST}.get(resp.status_code, FAILURE_UPSTREAM)
            return self._fail(request_id, latency_ms, city, state,
                              f"USPS returned HTTP {resp.status_code}",
                              resp.status_code, kind=kind)

        try:
            payload = resp.json()
        except Exception:  # noqa: BLE001
            return self._fail(request_id, latency_ms, city, state,
                              "USPS response was not JSON", resp.status_code)
        if not isinstance(payload, dict):
            return self._fail(request_id, latency_ms, city, state,
                              "USPS response was not a JSON object", resp.status_code)
        address = payload.get("address")
        if not isinstance(address, dict) or not any(
                isinstance(address.get(key), str) and address[key].strip()
                for key in ("streetAddress", "city", "state", "ZIPCode")):
            # A 200 with no address in it is not an observation of this address.
            return self._fail(request_id, latency_ms, city, state,
                              "USPS response carried no address", resp.status_code)

        result = self._parse(payload, street=street, city=city, state=state,
                             zip5=zip5, latency_ms=latency_ms)
        self.circuit.record_success()
        self.metrics.record_request(latency_ms=latency_ms,
                                    dpv=result.dpv_confirmed,
                                    zip4=bool(result.zip4))
        _safe_log(logging.INFO, "USPS address standardized",
                  request_id=request_id, endpoint=ADDRESS_ENDPOINT,
                  http_status=200, latency_ms=round(latency_ms, 1),
                  city=result.standardized_city or city,
                  state=result.standardized_state or state,
                  dpv=result.dpv_confirmed)
        return result

    def _fail(self, request_id: str, latency_ms: float, city: str, state: str,
              error: str, http_status: Optional[int],
              kind: str = FAILURE_UPSTREAM) -> USPSAddressResult:
        self.circuit.record_failure()
        self.metrics.record_error()
        self.metrics.record_fallback()
        _safe_log(logging.WARNING, "USPS address request unsuccessful",
                  request_id=request_id, endpoint=ADDRESS_ENDPOINT,
                  http_status=http_status, latency_ms=round(latency_ms, 1),
                  city=city, state=state, error=error)
        return USPSAddressResult(available=False, method="usps_error",
                                 failure_kind=kind,
                                 error=error, latency_ms=round(latency_ms, 2))

    @staticmethod
    def _parse(payload: Dict[str, Any], *, street: str, city: str, state: str,
               zip5: str, latency_ms: float) -> USPSAddressResult:
        address = payload.get("address")
        address = address if isinstance(address, dict) else {}
        extra = payload.get("additionalInfo")
        extra = extra if isinstance(extra, dict) else {}

        def text(value) -> str:
            return value.strip() if isinstance(value, str) else ""

        out_street = text(address.get("streetAddress"))
        out_city = text(address.get("city"))
        out_state = text(address.get("state"))
        out_zip5 = text(address.get("ZIPCode"))
        out_zip4 = text(address.get("ZIPPlus4"))

        dpv = str(extra.get("DPVConfirmation") or "").strip().upper()
        # Y = the whole address is deliverable. D and S mean the primary number
        # is deliverable but the secondary (suite/apt) is missing or wrong — mail
        # gets there, so they count as deliverable but NOT as confirmed.
        dpv_confirmed = dpv == "Y"
        is_deliverable = dpv in ("Y", "D", "S")

        corrections: List[str] = []
        for label, submitted, returned in (
            ("street", street, out_street),
            ("city", city, out_city),
            ("state", state, out_state),
            ("ZIP", zip5, out_zip5),
        ):
            if submitted and returned and submitted.strip().upper() != returned.upper():
                corrections.append(f"{label}: {submitted.strip()} → {returned}")

        return USPSAddressResult(
            available=True,
            method="usps_api",
            standardized_street=out_street or None,
            standardized_city=out_city or None,
            standardized_state=out_state or None,
            zip5=out_zip5 or None,
            zip4=out_zip4 or None,
            dpv_confirmed=dpv_confirmed,
            is_deliverable=is_deliverable,
            corrections=corrections,
            latency_ms=round(latency_ms, 2),
        )

    # ── Observability ────────────────────────────────────────────────────────

    def metrics_snapshot(self) -> Dict[str, Any]:
        return self.metrics.snapshot(self.circuit.status)

    def health(self, *, include_auth_detail: bool = False) -> Dict[str, Any]:
        """State-only. /health is a liveness probe and must not make a network
        call — reporting "Operational" here means configured with the circuit
        closed, not that USPS answered just now. The metrics in the same payload
        are what show whether it has actually been exercised."""
        if not self.configured:
            status = "Not configured — code normalization active"
        elif self._auth_failed:
            status = "Authentication failed"
        elif STATE_UNAVAILABLE in (self.address_quota.snapshot().get("last_state"),
                                   self.token_quota.snapshot().get("last_state")):
            status = "Call limiter unavailable — no USPS calls are being made"
        elif self.circuit.status == CircuitBreaker.OPEN:
            status = "Circuit breaker open"
        else:
            status = "Operational"
        out = {
            "status": status,
            "configured": self.configured,
            "environment": self.environment,
            "circuit_breaker": self.circuit.status,
            "metrics": self.metrics_snapshot(),
            # Call budget per USPS API product (counts, states and times only).
            # `shared_across_workers` False means each process counts for itself.
            "quota": {"addresses": self.address_quota.snapshot(),
                      "oauth": self.token_quota.snapshot()},
        }
        if include_auth_detail and self._auth_failed and self._auth_error:
            # USPS's own words for WHY, so an operator does not have to guess
            # between a wrong key, an inactive app and an unapproved one. Never
            # the credentials themselves. OPT-IN: only the administrator health
            # route asks for it. The default payload is copied into each delivery
            # job's stored readiness, which the viewer role can read, and gets
            # the status line only.
            out["auth_error"] = dict(self._auth_error)
            out["auth_retry_in_s"] = max(0, int(self._auth_hold_until - self._clock()))
            out["action_required"] = (
                "USPS rejected the configured Consumer Key / Consumer Secret. Check that "
                "USPS_CLIENT_ID and USPS_CLIENT_SECRET are the key and secret of one "
                "active, approved app on developers.usps.com, then restart the service.")
        return out


# ── Process-wide singleton ───────────────────────────────────────────────────
# The circuit breaker and metrics are only meaningful if every caller shares
# them. A per-call client would count to five failures forever and never open.

_client: Optional[USPSClient] = None


def get_usps_client() -> USPSClient:
    global _client
    if _client is None:
        _client = USPSClient()
    return _client


def reset_usps_client() -> None:
    """Drop the singleton. For tests and for re-reading env after a config change."""
    global _client
    _client = None
