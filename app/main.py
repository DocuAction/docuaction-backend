"""
DocuAction AI — Application Entry Point
v6.0.0 — Migration Intelligence Module Added
"""
import os
import time
import logging
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from sqlalchemy import text
from app.core.config import settings
from app.core.database import engine, Base

# Structured JSON logging with request/job/build correlation and credential
# redaction (app/core/logging_config.py). DOCUACTION_LOG_FORMAT=plain gives a
# human-readable line; redaction applies to it too. Installed before anything else logs.
from app.core.logging_config import configure_logging  # noqa: E402
configure_logging()
logger = logging.getLogger("docuaction")

# Interactive API docs are disabled in production (info-disclosure hardening) unless
# ENABLE_DOCS=true; they remain on in development. Disabling docs_url also disables the
# Swagger UI, ReDoc, and the OpenAPI schema endpoint.
_docs_enabled = (
    settings.is_development
    or getattr(settings, "ENABLE_DOCS", False)
    or getattr(settings, "ENABLE_OPENAPI", False)
)
app = FastAPI(
    title="DocuAction AI",
    version="6.0.0",
    description="Enterprise Intelligence Operating System — Document, Voice, Healthcare, and Migration Intelligence with Decision-Grade Governance",
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
)

# ── Middleware order (Starlette wraps in reverse add order: the LAST added is the
#    OUTERMOST). Innermost first:
#      ModuleGate  -> a path owned by a module disabled in this deployment profile
#                     answers 404 before any router (server-side module boundary;
#                     app/core/modules.py).
#      RateLimit   -> tiered limiter; CORS preflights are exempt inside it.
#      CORS        -> outside the limiter so a 429 carries CORS headers and the
#                     browser reports the real status instead of a CORS failure.
#      TrustedHost -> Host-header spoofing is rejected before anything
#                     else runs (FIX 8 — NIST SC-7).
#      (null-byte rejection, security headers: the two @app.middleware("http")
#       functions below, added after TrustedHost and therefore outside it)
#      RequestContext -> OUTERMOST (added last, below): binds X-Request-ID /
#                     traceparent for the whole request so every log line,
#                     error body and evidence row written inside carries the
#                     same id, and echoes X-Request-ID on every response.
from app.core.modules import ModuleGateMiddleware  # noqa: E402
app.add_middleware(ModuleGateMiddleware)

# ── Global API rate limiting (NIST SC-5 / DoS + third-party AI cost abuse). Uses the
#    existing in-memory tiered limiter (Free 60/min .. Enterprise high; identity from
#    the JWT, else client IP). Health/docs are exempt inside the middleware. This
#    complements the stricter, dedicated limits already on the auth endpoints. ──
from app.core.rate_limiter import RateLimitMiddleware  # noqa: E402
app.add_middleware(RateLimitMiddleware)

# ── CORS (FIX 8 — NIST SC-7). Wildcard removed; restricted to configured
#    origins. Credentials are not needed (auth is via the Authorization bearer
#    header, not cookies), and allow_credentials must never be True with a
#    wildcard, so it is False. ──
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    # Response headers a cross-origin caller may READ. Without this, only the
    # CORS-safelisted response headers (Cache-Control, Content-Type, ...) are
    # visible to browser JavaScript: the admin dry-run planner sets
    # X-Correlation-Id on its 200s and the header was on the wire, but
    # `response.headers.get("x-correlation-id")` returned null in the browser.
    # Exposing ONE named, non-sensitive correlation header — origins, methods,
    # credentials and request headers are unchanged.
    expose_headers=["X-Correlation-Id"],
)

# ── Trusted Host (FIX 8 — NIST SC-7) — reject Host-header spoofing. ──
app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.trusted_hosts)

# ── Registered-HTML gzip (DEF-2026-10-26-06, revised 2026-10-29) — compresses
#    the OUTGOING wire bytes of /api/reports/{id}/html ONLY, so the Azure App
#    Service platform-level content sniffer (confirmed live to inject a
#    <script> tag into that route's response regardless of declared
#    Content-Type) has no literal "<html"/"<script" text to find. Path-scoped
#    after pre-merge review found the earlier app-wide GZipMiddleware (a)
#    honoured `gzip;q=0` wrongly on every route, (b) newly blocked the event
#    loop compressing large unrelated responses (CSV exports), and (c) STILL
#    left this route unprotected for non-gzip clients and sub-500-byte bodies.
#    See app/core/report_html_gzip.py for the full reasoning, and the route
#    itself for the 406 that refuses to serve these bytes unprotected.
#    Applied here, not inside the route handler, so a direct in-process call
#    to the route function (every test in this codebase) is unaffected —
#    only a real HTTP request passes through this middleware.
#    NOT YET VERIFIED LIVE that this actually stops the injection; DEF-06
#    stays OPEN until a deployed repeated-download byte verification passes.
from app.core.report_html_gzip import RegisteredReportHTMLGzip  # noqa: E402
app.add_middleware(RegisteredReportHTMLGzip)


# ── Request-level NUL-byte rejection (AGT-SA-001 F-002 / Block 3 Suite A test A9).
#    Postgres cannot store or compare a NUL inside a text value, so a raw \x00 that
#    reaches any query raises at the driver and surfaces as HTTP 500 — a validation
#    failure reported as a server fault. Rejecting it here covers every route at
#    once, rather than relying on each handler remembering to call
#    reject_null_bytes(). URL only; see find_null_byte for why bodies are excluded. ──
from app.core.input_sanitize import find_null_byte  # noqa: E402
from app.core.error_handler import create_error_response  # noqa: E402


@app.middleware("http")
async def reject_null_bytes_middleware(request, call_next):
    offender = find_null_byte(request.url.path, request.url.query)
    if offender:
        return create_error_response(
            422, f"Invalid {offender}: null bytes are not permitted.",
            "INVALID_INPUT")
    return await call_next(request)


# ── Security response headers (FIX 8 — NIST SC-8 / SC-18). ──
@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = "default-src 'self'"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    return response


# ── Request correlation (2026-09-17 remediation). Added LAST so it is the
#    OUTERMOST middleware: the request id exists before TrustedHost, the rate
#    limiter or the module gate answer, and their error bodies carry it. ──
from app.core.request_context import RequestContextMiddleware  # noqa: E402
app.add_middleware(RequestContextMiddleware)


# ── OpenTelemetry / Azure Monitor export (2026-09-17 observability increment,
#    app/core/telemetry.py). Enabled only when OTEL_ENABLED=true AND
#    APPLICATIONINSIGHTS_CONNECTION_STRING is set; otherwise a documented no-op
#    (telemetry_status() says why). When enabled, the FastAPI instrumentation is
#    added here, AFTER RequestContextMiddleware, so the server span is open by
#    the time the request context binds trace_id/span_id from it. Safe failure:
#    a configuration error is logged once at WARNING and the app starts. ──
from app.core.telemetry import configure_telemetry  # noqa: E402
_telemetry = configure_telemetry(app)


# ── Global exception handlers — production never leaks stack traces, DB errors,
#    filesystem paths, or raw Python exceptions; the full error is logged internally
#    and a generic message is returned (NIST SI-11 / OWASP A05). ──
from app.core.error_handler import register_exception_handlers  # noqa: E402
register_exception_handlers(app)


@app.on_event("shutdown")
async def _close_usps_client():
    """Release the pooled USPS connections. Best-effort: a shutdown path that can
    raise turns a clean restart into a crash, and this holds nothing durable."""
    try:
        from app.tefca_registry.usps_client import _client
        if _client is not None:
            await _client.aclose()
    except Exception as e:
        logger.debug("USPS client close skipped: %s", e)


@app.on_event("startup")
async def startup():
    # Schema setup MUST succeed before serving traffic — if the DB is briefly
    # unavailable at boot, retry instead of silently skipping (a skipped column
    # migration breaks every User query, i.e. login/signup return 500).
    import asyncio, json, os
    try:
        from app.api.admin_users import MODULES
        all_areas = json.dumps([m["id"] for m in MODULES])  # 15 module ids
    except Exception:
        all_areas = "[]"

    # Register the Phase 1A platform configuration tables on the shared Base so
    # the create_all below creates them (idempotent — checkfirst / IF NOT EXISTS).
    # The Alembic migration 20260725_platform_config creates the same set.
    import app.platform_config  # noqa: F401  (registration side effect)
    # Register the Phase 1B TEFCA registry tables (tefca_reg_* / tefca_entity_*),
    # separate from the legacy app.Tefca tables. Migration: 20260725_tefca_registry.
    import app.tefca_registry  # noqa: F401  (registration side effect)

    # Ensure every column the User model expects exists on the live DB. create_all()
    # never adds columns to existing tables, so older/drifted databases can be
    # missing columns — and ANY missing column makes every User query (login/
    # signup) return 500. All statements are IF NOT EXISTS, so they are safe
    # no-ops when the column already exists.
    # GRANDFATHERING: allowed_modules' DEFAULT is the full area set, so existing
    # users keep all-areas access the moment the column is first added; new users
    # still start with [] via the ORM model default.
    user_columns = [
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS tenant_id VARCHAR(50) NOT NULL DEFAULT 'default'",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS company VARCHAR(255) DEFAULT ''",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS full_name VARCHAR(255) DEFAULT ''",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS role VARCHAR(20) DEFAULT 'contributor'",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS plan VARCHAR(20) DEFAULT 'free'",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT true",
        # Registration-security columns (P1 fix). DEFAULT true / 'active' GRANDFATHERS
        # every pre-existing account as already verified & active, so this fix never
        # locks out current users. New public signups are set to the pending state
        # explicitly by the signup endpoint (ORM), overriding these DB defaults.
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_verified BOOLEAN DEFAULT true",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS status VARCHAR(30) DEFAULT 'active'",
        # Session-invalidation epoch (enterprise hardening). No default => NULL for every
        # existing row, i.e. "never revoked", so current sessions are unaffected.
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS tokens_revoked_at TIMESTAMP",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_active_at TIMESTAMP DEFAULT now()",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT now()",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP DEFAULT now()",
        f"ALTER TABLE users ADD COLUMN IF NOT EXISTS allowed_modules JSON DEFAULT '{all_areas}'::json",
        # audit_logs (per-user activity trail) — repair drift so inserts/reads work.
        "ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS tenant_id VARCHAR(50) NOT NULL DEFAULT 'default'",
        "ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS resource_type VARCHAR(50)",
        "ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS resource_id VARCHAR(255)",
        "ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS details JSON",
        "ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS ip_address VARCHAR(50)",
        "ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT now()",
        # AT-001 / AT-009 (QA Round 3). These are MANDATORY here, not optional:
        # the ORM maps them, so every INSERT into audit_logs names them. Shipping
        # the model without the columns would fail every audited operation —
        # login, import, review decisions — with "column does not exist". That is
        # an outage of the audit trail, not a degraded feature.
        #
        # Nullable with no default, so adding them is a catalogue-only change in
        # Postgres and does not rewrite the table.
        #
        # Indexes and the historical backfill deliberately live in the Alembic
        # migration (20260817_audit_fields) rather than here: CREATE INDEX takes
        # a lock and an unbounded UPDATE could exceed the container start-time
        # limit on a large audit table. Neither is needed for correctness — the
        # read path derives event_type/outcome/correlation_id when the column is
        # NULL, so an un-backfilled row still reads correctly.
        "ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS event_type VARCHAR(50)",
        "ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS outcome VARCHAR(20)",
        "ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS correlation_id VARCHAR(64)",
        # Upload security scan — SHA-256 checksum of uploaded document bytes.
        # NULL for pre-existing rows (grandfathered); populated on new uploads.
        "ALTER TABLE documents ADD COLUMN IF NOT EXISTS checksum_sha256 VARCHAR(64)",
        # TEFCA verification confidence (0.0-1.0), written by
        # POST /api/tefca/registry/entities/{id}/verify. No default: NULL means
        # "never verified", which is not the same claim as 0.0 ("verified, and
        # every source disagreed"). create_all() cannot add a column to a table
        # that already exists, which is why this lives here.
        "ALTER TABLE tefca_reg_entities ADD COLUMN IF NOT EXISTS confidence_score DOUBLE PRECISION",
        # Soft delete for test/import cleanup. Same reason as above: create_all()
        # cannot add columns to an existing table.
        "ALTER TABLE tefca_reg_entities ADD COLUMN IF NOT EXISTS is_deleted BOOLEAN NOT NULL DEFAULT false",
        "ALTER TABLE tefca_reg_entities ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMP",
        # QA-1.6 — SHA-256 of an uploaded entity-import file, so the import
        # history can prove which bytes produced which rows. Same reason as the
        # columns above: create_all() cannot alter an existing table. NULL on
        # rows written before this existed, and not backfillable — the original
        # upload bytes were never retained.
        "ALTER TABLE tefca_import_history ADD COLUMN IF NOT EXISTS file_hash VARCHAR(64)",
    ]
    # FAIL-CLOSED SCHEMA GATE.
    #
    # Everything below creates or alters database objects. In production that
    # must not happen as a side effect of a process restart: the role that
    # creates a table OWNS it, and an owner can always UPDATE and DELETE its own
    # rows whatever the grants say. Production is missing the seven rce_* Area 1
    # tables and connects as the server administrator, so an ungated start would
    # create the immutability tables owned by an admin and make Area 1 inert
    # before it ever held data. See app/core/schema_guard.py.
    #
    # Skipping is safe for the running application in the only case that matters:
    # a database whose schema already matches the model, which is what an
    # Alembic-managed production database is. A database that does NOT match will
    # surface real errors instead of being silently repaired — which is the
    # intended behaviour, because silent repair is what hid the drift.
    from app.core.schema_guard import (create_all_except_migration_owned,
                                       log_schema_mutation_skipped, schema_mutation_allowed)

    if not schema_mutation_allowed():
        log_schema_mutation_skipped()
        return await _startup_after_schema()

    for attempt in range(1, 8):
        try:
            async with engine.begin() as conn:
                await conn.run_sync(create_all_except_migration_owned, Base.metadata)
                for stmt in user_columns:
                    await conn.execute(text(stmt))
            logger.info("DB schema verified (tables + all users columns; existing users grandfathered)")
            break
        except Exception as e:
            logger.warning(f"DB schema setup attempt {attempt}/7 failed, retrying: {e}")
            await asyncio.sleep(3)
    else:
        logger.error("DB schema setup FAILED after retries — User queries/login may 500 until fixed")

    return await _startup_after_schema()


async def _startup_after_schema():
    """Everything startup does that is NOT schema mutation.

    Split out so the schema gate can skip the create_all/ALTER block and still
    run the rest of boot unchanged. Nothing here creates or alters a table.
    """
    import asyncio, os  # noqa: F401  (same names the caller had in scope)
    from app.core.schema_guard import schema_mutation_allowed

    # TEFCA QA framework — ensure audit table + run platform readiness check.
    # Non-blocking: a failed check logs a warning and startup continues (skip_http
    # avoids self-calling the API before this process is serving).
    try:
        from app.Tefca import qa_engine
        from app.core.database import async_session_maker as _qa_sm
        async with _qa_sm() as _qa_s:
            # ensure_qa_table CREATEs a table, so it obeys the same gate. In
            # production the QA audit table is Alembic's to create; here it would
            # be created by whatever role the app connects as.
            if schema_mutation_allowed():
                await qa_engine.ensure_qa_table(_qa_s)
            _readiness = await qa_engine.PlatformReadinessCheck().run(_qa_s, skip_http=True)
            _golden = await qa_engine.run_golden_regression(_qa_s)
        logger.info(f"TEFCA QA readiness: ready={_readiness['ready']} score={_readiness['score']} "
                    + ", ".join(f"{c['name']}={'ok' if c['passed'] else 'FAIL'}" for c in _readiness['checks']))
        if _golden['drift_detected']:
            logger.error(f"TEFCA QA GOLDEN-RECORD DRIFT DETECTED: {_golden['failing_cases']}")
        else:
            logger.info(f"TEFCA QA golden regression: {_golden['passed']}/{_golden['total']} passed (no drift)")
        # Continuous QA monitor (separate scheduler; gated by ENABLE_QA_MONITOR, default off).
        from app.Tefca.qa_monitor import start_qa_monitor
        start_qa_monitor()
    except Exception as e:
        logger.warning(f"TEFCA QA startup check skipped: {e}")

    # Bulletin Intelligence — durable store + restore prior state across restarts.
    # PROFILE-GATED: a deployment whose program profile does not serve the
    # bulletin module (e.g. TEFCA_ARC) must not initialise its store, hydrate
    # its briefings or run its scheduler. The HTTP gate alone (404 before
    # routing) did not stop these background services (independent checker
    # finding, 2026-09-14). Default profile ALL: unchanged behaviour.
    from app.core.modules import module_enabled as _module_enabled
    if not _module_enabled("bulletin_intelligence"):
        logger.info("Bulletin store/scheduler skipped: module disabled in the deployment profile")
        _bulletin_served = False
    else:
        _bulletin_served = True
        try:
            from app.bulletin_intelligence.bulletin_store import init_store
            from app.bulletin_intelligence.engine import hydrate_from_store
            if await init_store():
                await hydrate_from_store()
        except Exception as e:
            logger.warning(f"Bulletin store init/hydrate skipped: {e}")

    # Bulletin Intelligence — 6AM daily delivery scheduler.
    # Gated behind ENABLE_SCHEDULER so multiple identical deployments can share
    # ONE database without both running the daily cycle — which would write
    # duplicate briefings to the DB and email subscribers two copies of each
    # briefing. Set ENABLE_SCHEDULER=true on exactly ONE box (the live one);
    # leave it unset on any spare/duplicate box. Default off = safe (no sends).
    if not _bulletin_served:
        logger.info("Bulletin scheduler DISABLED (module not served by the deployment profile)")
    elif os.getenv("ENABLE_SCHEDULER", "false").strip().lower() == "true":
        try:
            from app.bulletin_intelligence.scheduler import start_scheduler
            start_scheduler()
            logger.info("Bulletin scheduler ENABLED (ENABLE_SCHEDULER=true)")
        except Exception as e:
            logger.warning(f"Bulletin scheduler not started: {e}")
    else:
        logger.info("Bulletin scheduler DISABLED (set ENABLE_SCHEDULER=true to enable)")

    # PPEF ingestion — its OWN scheduler (poller + stale-job reaper).
    #
    # Separate from the bulletin scheduler on purpose. Bulletin is gated behind
    # ENABLE_SCHEDULER because two boxes running it would email subscribers two
    # copies of the same briefing — a side effect that cannot be taken back. PPEF
    # has no such hazard: duplicate execution is refused by the DATABASE (a
    # partial unique index over active jobs, plus FOR UPDATE SKIP LOCKED on the
    # claim), so a second poller finds nothing to claim rather than loading a
    # quarter twice. It therefore starts unconditionally, and it must: the reaper
    # is what recovers jobs orphaned by the recycle that just happened.
    #
    # Failure to start is logged and swallowed. A scheduler that cannot start is
    # a degraded loader, not a reason to refuse to serve the application.
    try:
        from app.Tefca.ppef_scheduler import start_ppef_scheduler
        start_ppef_scheduler()
    except Exception as e:
        logger.warning(f"PPEF scheduler not started: {e}")

    # Controlled export generation, same reasoning as above: the workbook takes
    # minutes at the delivered population, so the work lives in the database and
    # a poller runs it. Without this the queue still accepts jobs — they simply
    # sit QUEUED, which is visible rather than silent.
    try:
        from app.reports.export_scheduler import start_export_scheduler
        start_export_scheduler()
    except Exception as e:
        logger.warning(f"Export scheduler not started: {e}")

    # Official ONC/RCE delivery processing, same reasoning again: a delivery is
    # minutes of work at 23K records and considerably more at 100K, so the work
    # lives in the database and a poller runs it. Unconditional for the same
    # reason PPEF is — duplicate execution is refused by the DATABASE (partial
    # unique index over active jobs, FOR UPDATE SKIP LOCKED on the claim), and
    # the reaper is what recovers deliveries orphaned by the recycle that just
    # happened. Without this the queue still accepts registrations; they sit
    # QUEUED, which is visible rather than silent.
    try:
        from app.tefca_registry.rce.delivery_scheduler import (
            start_delivery_scheduler)
        start_delivery_scheduler()
    except Exception as e:
        logger.warning(f"Delivery scheduler not started: {e}")

    # IQVIA Release-1 chunked upload + staging, same reasoning: the real
    # HCP_ADDR extract is ~3.8GB / ~6.8M rows, minutes-to-hours of work, so
    # the import job lives in the database and a poller runs it -- not a
    # request-scoped BackgroundTask that dies with this process. Duplicate
    # execution of the same snapshot's import is refused by the DATABASE
    # (partial unique index over active import jobs, FOR UPDATE SKIP LOCKED
    # on the claim); the reaper is what recovers an import orphaned by a
    # restart mid-run and requeues it (bounded retries) rather than leaving
    # it RUNNING forever. Without this the queue still accepts staged
    # uploads; they sit QUEUED, which is visible rather than silently lost.
    try:
        from app.tefca_registry.rce.iqvia_import_scheduler import (
            start_iqvia_import_scheduler)
        start_iqvia_import_scheduler()
    except Exception as e:
        logger.warning(f"IQVIA import scheduler not started: {e}")

    # ═══ EVIDENCE VOCABULARY CONTRACT (B5 / E1) ═══
    #
    # STAGE A: report-only at startup, FATAL in CI. `load_rules` already raises
    # on an unregistered signal when the rules are next loaded; this pass runs
    # the same check eagerly so a rule row inserted since the last deploy is
    # visible on boot rather than on first classification.
    #
    # STAGE B (VOCABULARY_CONTRACT_STARTUP_MODE=fatal) is DELIBERATELY OPT-IN and
    # must remain so until the Azure dev/prod review_rules inventory confirms no
    # unregistered signal exists. Shipping straight to fatal would trade a
    # silent-miss risk for an availability risk — a production start failure over
    # a rule row nobody has inventoried.
    try:
        from app.core.vocabulary_contract import (
            assert_vocabulary_contract_at_startup, startup_mode)
        from app.tefca_registry.bucket_classifier import SEED_RULES_V2
        from app.core.database import async_session_maker
        from sqlalchemy import select as _select
        from app.tefca_registry import models as _reg

        rules = SEED_RULES_V2
        try:
            async with async_session_maker() as _s:
                rows = (await _s.execute(
                    _select(_reg.ReviewRule).where(_reg.ReviewRule.is_active.is_(True))
                )).scalars().all()
            if rows:
                rules = [{"rule_code": r.rule_code, "name": r.name, "bucket": r.bucket,
                          "priority": r.priority, "conditions": r.conditions or {},
                          "version": r.version} for r in rows]
        except Exception as e:  # noqa: BLE001 — fall back to the seed definitions
            logger.info(f"vocabulary contract: using seed rules ({type(e).__name__})")

        summary = assert_vocabulary_contract_at_startup(rules)
        logger.info(
            "Evidence vocabulary contract [%s]: %d/%d rule conditions ready, "
            "%d not ready",
            summary["mode"], summary["conditions_ready"], summary["conditions_total"],
            len(summary["conditions_not_ready"]))
    except Exception as e:
        # A raise here means CHECK 4 fired in Stage B, which is intended to stop
        # startup. Anything else must not.
        from app.core.vocabulary_contract import (
            UnknownSignalReference as _USR, startup_mode as _sm)
        if isinstance(e, _USR) and _sm() == "fatal":
            raise
        logger.warning(f"Vocabulary contract check skipped: {e}")


# Cached TEFCA connector probe. /health is polled frequently by load balancers,
# so the live probe result is cached for 60s to avoid hammering the source APIs.
_TEFCA_PROBE = {"ts": 0.0, "value": None}
_TEFCA_PROBE_TTL = 60.0


async def _probe_tefca():
    """Real connector probe (cached). The TEFCA health status is DERIVED from a
    live probe — never hardcoded (FIX 1). 'active' only when the core keyless
    public sources (NPPES/LEIE/PECOS) actually respond."""
    now = time.monotonic()
    cached = _TEFCA_PROBE["value"]
    if cached is not None and (now - _TEFCA_PROBE["ts"]) < _TEFCA_PROBE_TTL:
        return cached
    try:
        from app.Tefca.connectors import SourceConnectorManager
        probe = await SourceConnectorManager().health_check()
        core_live = any(probe.get(s, {}).get("live") for s in ("NPPES", "OIG_LEIE", "PECOS"))
        result = {"status": "active" if core_live else "degraded", "connectors": probe}
    except Exception as e:
        result = {"status": "import_failed", "connectors": {"error": str(e)}}
    _TEFCA_PROBE.update(ts=now, value=result)
    return result


@app.get("/health")
async def health():
    """Liveness and build identity. PUBLIC, so it says only what a load balancer
    and a deploy gate need (remediation contract 2026-09-17, section 8):

        status, service, version, git_sha, build_time, environment,
        modules{name: active|disabled}

    Nothing else: no connector probe results, no scheduler state, no USPS client
    state, no migration revision. Those are operational facts and live on
    `GET /api/admin/health` (admin). The deploy workflows read `status` and
    `git_sha` from here; both are kept.

    A module the deployment profile does not serve answers 404 at the gate, so
    it is reported "disabled", never "active" (independent checker finding,
    2026-09-14). `tefca_review_protocol` is now profile-derived as well: whether
    the TEFCA module is SERVED is a fact about this deployment; whether its
    upstream sources answer is a connector fact and is reported on admin health.
    """
    from app.core import request_context
    from app.core.modules import module_enabled, path_served

    def _profiled(module_id: str) -> str:
        return "active" if module_enabled(module_id) else "disabled"

    identity = request_context.build_identity()
    return {
        "status": "healthy",
        "service": request_context.SERVICE_NAME,
        "version": identity["version"],
        # Commit and build time baked into the image (Dockerfile ARG GIT_SHA /
        # BUILD_TIME); "unknown" means the image was not built by the release
        # workflow and cannot be attributed to a commit.
        "git_sha": identity["git_sha"],
        "build_time": identity["build_time"],
        "environment": identity["environment"],
        "modules": {
            "documents": "active" if path_served("/api/documents") else "disabled",
            "audio": _profiled("meeting_intelligence"),
            "healthcare": _profiled("healthcare_claims"),
            "data_systems": "active",
            "comparison": _profiled("document_automation"),
            "extraction": _profiled("document_automation"),
            "automation": _profiled("document_automation"),
            "tefca_review_protocol": _profiled("tefca_arc"),
            "case_management": _profiled("case_management"),
            "bulletin_intelligence": _profiled("bulletin_intelligence"),
        },
    }


@app.get("/api/config")
async def get_config(request: Request):
    """Which backend is this, really — deliberately unauthenticated.

    A frontend built against the wrong API cannot detect that on its own: the
    URL it calls is baked into its bundle, so it has no second opinion. This
    endpoint is that second opinion, which is why it must answer before login.
    It returns only what the caller already knows by virtue of reaching it (the
    host it dialled) plus the environment name, so there is nothing here worth
    authenticating.
    """
    from app.core.modules import profile_summary
    summary = profile_summary()
    return {
        "environment": os.getenv("ENVIRONMENT", "unknown"),
        "version": "6.0.0",
        # Same value /health reports; lets a frontend show which backend build
        # it is talking to before login (contract section 6 `build` block).
        "git_sha": os.environ.get("GIT_SHA", "unknown"),
        "api_host": request.url.hostname,
        # Deployment program profile: the program name and the module ids this
        # deployment SERVES (public-safe). Lets a frontend built for one program
        # detect a backend serving another. The list of modules the deployment
        # does NOT serve is deliberately not published: a module that is absent
        # from a deployment answers 404 and is not meant to be discoverable from
        # it (independent checker finding, 2026-09-14).
        "program": summary["program"],
        "enabled_modules": summary["enabled_modules"],
    }


def safe_load(module_path: str, prefix: str):
    """Safely load a router module — if it fails, log and continue."""
    try:
        import importlib
        mod = importlib.import_module(module_path)
        app.include_router(mod.router)
        logger.info(f"Loaded: {prefix}")
    except Exception as e:
        logger.warning(f"Skipped {prefix}: {e}")


# ═══ CORE ROUTES ═══
safe_load("app.api.routes", "core")

# ═══ MICROSOFT ENTRA ID SSO (additional login option; email/password unaffected) ═══
safe_load("app.api.azure_auth_routes", "azure-auth")

# ═══ TOKEN REFRESH (rotation) ═══
# /api/auth/refresh existed but was never mounted, and login discarded the
# refresh token — so 15-minute non-admin sessions were unrenewable
# (MQA-2026-007). Both halves are fixed together.
safe_load("app.api.auth_endpoints", "auth-refresh")

# ═══ AUDIO (Whisper transcription) ═══
safe_load("app.api.audio_routes", "audio")

# ═══ ADMIN — USER & AREA ACCESS MANAGEMENT ═══
safe_load("app.api.admin_users", "admin-users")

# ═══ ADMIN — OPERATIONAL HEALTH (admin role) ═══
# Connector probe, scheduler, USPS client state, migration revision and database
# reachability moved here from the public /health (contract section 8). Registered
# directly, not through safe_load: if the operator view cannot import, that is a
# startup failure worth seeing rather than a 404 the operator chases later.
from app.api.admin_health import router as admin_health_router  # noqa: E402
app.include_router(admin_health_router)

# ═══ ENTERPRISE ROUTES ═══
safe_load("app.api.enterprise_routes", "enterprise")
safe_load("app.api.validation_routes", "validation")
safe_load("app.api.decision_intel_routes", "decision-intel")
safe_load("app.api.intelligence_routes", "intelligence")
safe_load("app.api.export", "export")
safe_load("app.api.templates", "templates")
safe_load("app.api.meeting_routes", "meetings")
safe_load("app.api.password_reset", "password")
safe_load("app.api.plans", "plans")

# ═══ SLA + ESCALATION ENGINE ═══
safe_load("app.api.sla_routes", "sla")

# ═══ HEALTHCARE CLAIMS INTELLIGENCE ═══
safe_load("app.api.healthcare_claims_routes", "healthcare-claims")

# ═══ WOW FEATURES ═══
safe_load("app.api.wow_routes", "wow-features")

# ═══ MIGRATION INTELLIGENCE ═══
safe_load("app.api.migration_routes", "migration")

# ═══ TEFCA REVIEW PROTOCOL (ONC Contract 7571MN26F80064) ═══
# Core contract deliverable — registered UNCONDITIONALLY. If it cannot import,
# the application MUST fail to start. We do NOT route it through safe_load, which
# would swallow an import error and silently turn every /api/v1/tefca/* endpoint
# into a 404 while /health falsely reported it "active". A broken TEFCA module is
# a hard startup failure, by design.
from app.Tefca import router as tefca_router  # noqa: E402  (fail-loud on import error)
from app.Tefca.routes import tefca_dashboard_router  # noqa: E402
app.include_router(tefca_router)
app.include_router(tefca_dashboard_router)  # executive dashboard at /api/tefca/*
logger.info("Loaded: tefca-review-protocol + dashboard (REQUIRED — unconditional registration)")

# ═══ TEFCA REGISTRY (Phase 2A) — new normalized entity registry + verification ═══
# Read/query + verification API at /api/tefca/registry/*, separate from the legacy
# TEFCA routers above. Over the tefca_reg_* tables (Phase 1B).
from app.tefca_registry.routes import router as tefca_registry_router  # noqa: E402
app.include_router(tefca_registry_router)

# TEFCA ARC Tasks 3-5 — versioned rules, sampling, reviews, reports, priority
# review. Separate router because the review engine changes when ONC guidance
# changes, which is a different cadence from the registry CRUD beneath it.
from app.tefca_registry.review_routes import router as tefca_review_router  # noqa: E402
app.include_router(tefca_review_router)
logger.info("Loaded: tefca-arc-review (Tasks 3-5 — /api/tefca/review-rules, /samples, /reviews, /reports)")
logger.info("Loaded: tefca-registry (Phase 2A — /api/tefca/registry/*)")

# USPS observability at /api/v1/usps/*. safe_load, not a hard import: these are
# metrics endpoints, and losing them must never take the API down.
safe_load("app.tefca_registry.usps_routes", "usps-metrics")

# ═══ RCE INGESTION PIPELINE ═══
# Area 1 (immutable) -> quality -> Issue Ledger -> Area 2 -> canonical registry.
# No mutating route exists for Area 1 — see app/tefca_registry/rce/repository.py.
safe_load("app.tefca_registry.rce.routes", "tefca-rce-pipeline")

# Official ONC/RCE delivery registration (asynchronous) + the operational
# dashboard, at /api/tefca/rce/official-deliveries and /delivery-jobs/*.
# Separate module from the pipeline routes above so that module's load-bearing
# "Area 1 has no mutating route" guarantee stays small enough to verify by
# reading it. Neither module mutates Area 1.
safe_load("app.tefca_registry.rce.delivery_routes", "tefca-rce-deliveries")

# IQVIA Release 1 application journey (stage -> approve -> match), gated by
# ENABLE_IQVIA_SOURCES + reviewer floor inside the module itself -- loaded
# unconditionally like the other RCE route modules; the flag controls access,
# not whether the routes exist at all.
safe_load("app.tefca_registry.rce.iqvia_routes", "tefca-rce-iqvia")
# Advisory HCP_AFFIL consumption: router is empty unless ENABLE_IQVIA_AFFILIATION_CONSUMPTION.
safe_load("app.tefca_registry.rce.iqvia_affiliation_routes", "tefca-rce-iqvia-affiliation")
# Review Hub: one read-only overview (capabilities, run history, readiness) for
# /tefca-arc/insights. GET only; every act keeps its own gate in its own module.
safe_load("app.tefca_registry.review_hub", "tefca-review-hub")

# DEF-004 governed original-artifact restoration: DEV-only, admin-only,
# feature-flagged restore of a delivery's preserved original from a
# pre-staged private blob — runs inside THIS process so it can use the
# resolved DATABASE_URL and the container's own managed identity, neither of
# which an operator's own machine can reach. The module attaches its one
# route ONLY when ENVIRONMENT=development AND ENABLE_DEV_RESTORE_ORIGINAL=true;
# otherwise `router` carries no routes and this include is a no-op. See
# app/tefca_registry/rce/admin_restore_routes.py.
safe_load("app.tefca_registry.rce.admin_restore_routes", "tefca-rce-admin-restore")

# Preflight (pre-classification schema/identifier/context checks), shadow
# reassessment (classifier-only re-run over persisted evidence, pinned and
# approval-bound) and the consolidated analyst workspace (2026-10-03). Writes
# only its own append-only tables; successor publication is refused outside
# SHADOW_PUBLICATION_MODE=local_test. See
# app/tefca_registry/rce/preflight_shadow_routes.py.
safe_load("app.tefca_registry.rce.preflight_shadow_routes", "tefca-rce-preflight-shadow")

# Cross-delivery issue history (NPI and partOf/QHIN). Read-only GET; the flag
# ENABLE_ISSUE_HISTORY (default off) makes it answer 404.
safe_load("app.tefca_registry.rce.issue_history_routes", "tefca-rce-issue-history")

# Month-to-month record investigation: search by NPI/HCID/TEFCAID/name/QHIN,
# delivery history by HCID, and field-by-field comparison between two
# selected deliveries. Read-only GETs only; reuses issue_history_core's own
# feed-scoped access control rather than a separate rule. See
# app/tefca_registry/rce/record_history_routes.py.
safe_load("app.tefca_registry.rce.record_history_routes", "tefca-rce-record-history")

# Program Manager + Analyst workflow surface at /api/tefca/workflow/*:
# QHIN work organisation, workload distribution, and the analyst verification
# workspace. Read surface plus one audited bulk-assignment write; it creates no
# second path for sampling, determination or QA — those stay in review_routes.
safe_load("app.tefca_registry.workflow_routes", "tefca-arc-workflow")

# ═══ REPORTS ═══
# Federal reporting engine at /api/reports/*. Reads FROZEN verification results
# through the Report Data Service; generation never triggers a source lookup or
# a D1-D6 / B1-B4 evaluation.
#
# CANONICAL contract-facing report path, so it is registered UNCONDITIONALLY for
# the same reason the TEFCA router above is: safe_load swallows an ImportError
# and turns every /api/reports/* endpoint into a 404 while the service still
# reports itself healthy. For a deliverable path that failure mode is worse than
# not starting — an operator chasing a missing report would have no signal, and
# the legacy generators would quietly keep serving in its place.
from app.reports.routes import router as reports_router  # noqa: E402
app.include_router(reports_router)
logger.info("Loaded: reports (CANONICAL — /api/reports/*, unconditional registration)")

# ═══ LEARNING CENTER ═══
# Operator guidance at /api/learning/*. CORE and programme-agnostic: it serves
# whatever programmes have registered content, and imports nothing from TEFCA.
# Importing the TEFCA content module is what registers the TEFCA programme, so
# it must happen before the first request rather than lazily.
from app.core.learning.routes import router as learning_router  # noqa: E402
# `from ... import` deliberately: `import app.Tefca.learning_content`
# rebinds the local name `app` to the package and shadows the FastAPI
# instance, which fails on the very next line.
from app.Tefca import learning_content as _tefca_learning  # noqa: E402,F401
from app.Tefca.learning_routes import router as tefca_methodology_router  # noqa: E402
app.include_router(learning_router)
app.include_router(tefca_methodology_router)
logger.info("Loaded: learning-center (/api/learning/*) + tefca-methodology")

# ═══ CASE MANAGEMENT ═══
safe_load("app.case_management", "case-management")

# ═══ BULLETIN INTELLIGENCE (FCC Daily News — 6AM ET) ═══
safe_load("app.bulletin_intelligence.routes", "bulletin-intelligence")
safe_load("app.bulletin_intelligence.bulletin_download_routes", "bulletin-downloads")

logger.info("DocuAction AI v6.0.0 ready — TEFCA + Bulletin Intelligence + All Modules registered")
