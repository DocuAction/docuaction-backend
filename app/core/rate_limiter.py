"""
API Rate Limiting & Burst Protection
Tier-based limits: Free=60/min, Pro=200/min, Business=500/min, Enterprise=unlimited
In-memory sliding window counter (no Redis dependency for MVP).
"""
import time
import logging
from collections import defaultdict
from fastapi import Request, HTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from app.core.client_ip import get_client_ip

logger = logging.getLogger("docuaction.ratelimit")

# ═══ RATE LIMIT TIERS ═══
RATE_LIMITS = {
    "free": {"requests_per_minute": 60, "burst_max": 10},
    "pro": {"requests_per_minute": 200, "burst_max": 30},
    "business": {"requests_per_minute": 500, "burst_max": 50},
    "enterprise": {"requests_per_minute": 10000, "burst_max": 500},
    "admin": {"requests_per_minute": 10000, "burst_max": 500},
    "default": {"requests_per_minute": 60, "burst_max": 10},
}

# Role -> tier. Every role the platform defines (app/core/security.py
# ROLE_HIERARCHY) is listed on purpose: an unlisted role silently fell into the
# free tier (60/min, burst 10 per 5 s), which is what happened to every TEFCA
# operational role — program_manager, qalead, senior_analyst, reviewer — whose
# Mission Control fan-out alone can exceed a 10-request burst. Unknown roles
# still fall to "free" (fail closed); this table only makes the known ones
# explicit. Limits are not raised globally and the limiter is never disabled.
#
# 2026-10-04 (Round 26): "viewer" was the one AUTHENTICATED role left out of
# this fix, sharing the "free" tier with unauthenticated/unknown traffic even
# though it is a verified, role-checked account making ordinary read requests
# through the same multi-request pages every other role uses. Reproduced
# directly in a real browser: opening the delivery list and then a delivery
# detail page -- two ordinary page loads, no Mission Control fan-out needed --
# hit "Rate limit exceeded ... 60 requests/minute allowed for free tier."
# Moved to "pro" (200/min, burst 30), one tier above the shared anonymous
# floor and the same tier "contributor" already has -- NOT business/
# enterprise, since a read-only role should not receive the same allowance
# as a role that claims and decides cases. Rate limiting for viewer is not
# removed or raised without bound; abuse protection is retained.
TIER_BY_ROLE = {
    "admin": "enterprise",
    "program_manager": "business",
    "qalead": "business",
    "senior_analyst": "business",
    "reviewer": "business",
    "manager": "business",
    "contributor": "pro",
    "viewer": "pro",
}


def tier_for_role(role) -> str:
    """Tier for a JWT role claim, resolving the platform's role aliases
    ("pm", "qa lead", "senior analyst", ...) the same way RBAC does."""
    try:
        from app.core.security import canonical_role
        key = canonical_role(role)
    except Exception:
        key = str(role or "").strip().lower()
    return TIER_BY_ROLE.get(key, "free")


# Sliding window storage: {user_key: [timestamp, timestamp, ...]}
_request_log = defaultdict(list)
_burst_log = defaultdict(list)


def _clean_old_entries(entries: list, window_seconds: int) -> list:
    """Remove entries older than the window."""
    cutoff = time.time() - window_seconds
    return [t for t in entries if t > cutoff]


def check_rate_limit(user_key: str, tier: str = "free") -> dict:
    """
    Check if a request is within rate limits.
    Returns: {"allowed": True/False, "remaining": int, "reset_in": int}
    """
    limits = RATE_LIMITS.get(tier, RATE_LIMITS["default"])
    max_requests = limits["requests_per_minute"]
    burst_max = limits["burst_max"]
    now = time.time()

    # Clean old entries (60-second window for rate limit)
    _request_log[user_key] = _clean_old_entries(_request_log[user_key], 60)

    # Check rate limit
    current_count = len(_request_log[user_key])
    if current_count >= max_requests:
        oldest = min(_request_log[user_key]) if _request_log[user_key] else now
        reset_in = int(60 - (now - oldest))
        logger.warning(f"RATE LIMIT HIT | user={user_key} tier={tier} count={current_count}/{max_requests}")
        return {"allowed": False, "remaining": 0, "reset_in": max(reset_in, 1), "limit": max_requests}

    # Check burst (5-second window)
    _burst_log[user_key] = _clean_old_entries(_burst_log[user_key], 5)
    burst_count = len(_burst_log[user_key])
    if burst_count >= burst_max:
        logger.warning(f"BURST LIMIT HIT | user={user_key} tier={tier} burst={burst_count}/{burst_max}")
        return {"allowed": False, "remaining": 0, "reset_in": 5, "limit": max_requests}

    # Allow request
    _request_log[user_key].append(now)
    _burst_log[user_key].append(now)

    return {
        "allowed": True,
        "remaining": max_requests - current_count - 1,
        "reset_in": 60,
        "limit": max_requests,
    }


class RateLimitMiddleware(BaseHTTPMiddleware):
    """
    FastAPI middleware that enforces rate limits on all API endpoints.
    Extracts user identity from JWT token or falls back to IP address.
    """
    # Endpoints exempt from rate limiting
    EXEMPT_PATHS = {"/", "/health", "/docs", "/redoc", "/openapi.json"}

    async def dispatch(self, request: Request, call_next):
        path = request.url.path

        # Skip rate limiting for health checks and docs
        if path in self.EXEMPT_PATHS or path.startswith("/docs") or path.startswith("/redoc"):
            return await call_next(request)

        # CORS preflights carry no credentials, change no state and are answered
        # by the CORS middleware without reaching a router. Counting them against
        # the caller's IP bucket meant that every real request from a browser
        # (which preflights each Authorization-bearing call) spent two units, and
        # a shared office egress address hit the free-tier burst on preflights
        # alone — surfacing in the browser as a CORS failure, not as a 429. The
        # actual requests behind the preflights are still limited below.
        if request.method == "OPTIONS":
            return await call_next(request)

        # Determine user key and tier
        user_key, tier = self._extract_identity(request)

        # Check rate limit
        result = check_rate_limit(user_key, tier)

        if not result["allowed"]:
            from app.core.error_handler import create_error_response
            # 2026-10-04 (Round 26): the internal billing-style tier name
            # ("free"/"pro"/"business") used to be interpolated directly into
            # this user-facing message ("...allowed for free tier.") -- SaaS
            # pricing-plan language with no meaning in this platform, and
            # specifically confusing to an authenticated, role-verified Viewer
            # who saw the word "free" for a plan they never selected. The
            # actionable number (the limit itself) is kept; the internal tier
            # name is not shown.
            return create_error_response(
                status_code=429,
                error=(f"Rate limit exceeded. {result['limit']} requests per minute "
                       f"are allowed for your account. Please wait and try again."),
                code="RATE_LIMIT_EXCEEDED",
            )

        # Process request and add rate limit headers
        response = await call_next(request)
        response.headers["X-RateLimit-Limit"] = str(result["limit"])
        response.headers["X-RateLimit-Remaining"] = str(result["remaining"])
        response.headers["X-RateLimit-Reset"] = str(result["reset_in"])
        return response

    def _extract_identity(self, request: Request) -> tuple:
        """Extract user ID and tier from JWT, or fall back to IP."""
        auth = request.headers.get("authorization", "")
        if auth.startswith("Bearer "):
            try:
                from app.core.config import settings
                from app.core.token_purpose import ACCESS, decode_for_purpose
                payload = decode_for_purpose(
                    auth.replace("Bearer ", ""), settings.SECRET_KEY, ACCESS)
                user_id = payload.get("sub", "unknown")
                role = payload.get("role", "contributor")
                return f"user:{user_id}", tier_for_role(role)
            except Exception:
                pass

        # Fallback to IP address
        client_ip = get_client_ip(request) or "unknown"
        return f"ip:{client_ip}", "free"
