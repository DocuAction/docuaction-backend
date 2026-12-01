"""Per-role endpoint authorization — asserted in BOTH directions.

WHY THIS FILE EXISTS (the P0 this suite failed to catch)

test_rbac.py checks the hierarchy as pure arithmetic and the endpoints only in the
DENY direction, because minting a token per role "would mean seeding users". That
gap is exactly where the P0 lived: every TEFCA endpoint was reachable ONLY by admin,
and nothing failed, because no test ever asserted that a non-admin role gets IN.
A guard that denies everyone passes a deny-only suite perfectly.

Three defects composed into it:

  1. app/api/admin_users.py VALID_ROLES omitted reviewer / senior_analyst / qalead /
     program_manager, so the highest assignable non-admin role was manager (3).
  2. app/Tefca/routes.py floored the whole /api/v1/tefca router at reviewer (4) —
     above every assignable non-admin role — so all TEFCA reads were admin-only.
  3. AppLayout.js omitted bulletin_intelligence from ALWAYS_ALLOWED, so with
     allowed_modules defaulting to [], bulletin was admin-only in the UI.

HOW THE ALLOW DIRECTION IS TESTED WITHOUT A DATABASE

get_db is overridden with a stub session that resolves the bearer's user lookup to
an in-memory User. That is all require_role() and get_current_user() need. The
endpoint body then runs against the same stub and will usually fail — which is
fine and is the point: this file asserts the AUTHORIZATION outcome only.

  denied  == status 403
  allowed != status 403   (200 / 404 / 422 / 500 all mean the guard let it through)

Asserting "not 403" rather than "200" is deliberate. Requiring 200 would force this
file to carry a working database and a fixture per endpoint, and the thing under
test — the role gate — would be the least of what could break it.
"""
import re
import uuid
from pathlib import Path

import pytest

from app.core.database import get_db
from app.core.security import ROLE_HIERARCHY, create_access_token
from app.main import app

DENIED = 403


# ── in-memory user + db stub ─────────────────────────────────────────────────

class _User:
    """The attributes _enforce_account_state() and the route bodies read."""

    def __init__(self, role):
        self.id = str(uuid.uuid4())
        self.email = f"{role}@test.local"
        self.full_name = f"{role} tester"
        self.company = ""
        self.role = role
        self.plan = "enterprise"
        self.tenant_id = "default"
        self.is_active = True
        self.is_verified = True
        self.status = "active"
        self.tokens_revoked_at = None
        self.allowed_modules = []
        self.created_at = None


class _Result:
    def __init__(self, user):
        self._user = user

    def scalar_one_or_none(self):
        return self._user

    def scalar(self):
        return 0

    def scalars(self):
        return self

    def all(self):
        return []

    def first(self):
        return None

    def __iter__(self):
        return iter(())


class _Session:
    def __init__(self, user):
        self._user = user

    async def execute(self, *a, **k):
        return _Result(self._user)

    async def commit(self):
        return None

    async def refresh(self, *a, **k):
        return None

    async def close(self):
        return None

    def add(self, *a, **k):
        return None


@pytest.fixture
def as_role(client):
    """Return a caller for `role`: (method, path, **kw) -> Response.

    Installs a get_db override resolving to a user with that role, and signs a
    real access token carrying it — the same token shape login mints.
    """
    def _make(role):
        assert role in ROLE_HIERARCHY, f"unknown role {role!r}"
        user = _User(role)

        async def _override():
            yield _Session(user)

        app.dependency_overrides[get_db] = _override
        token = create_access_token({"sub": user.id, "role": role})
        headers = {"Authorization": f"Bearer {token}"}

        def call(method, path, **kw):
            kw.setdefault("headers", {}).update(headers)
            return client.request(method, path, **kw)

        return call

    yield _make
    app.dependency_overrides.pop(get_db, None)


# Endpoints that a viewer (level 1) must be able to READ. Before the fix every one
# of these answered 403 to every non-admin role.
VIEWER_READS = [
    "/api/tefca/dashboard/summary",
    "/api/tefca/dashboard/trends",
    "/api/tefca/reports",
    "/api/tefca/reviews",
    "/api/tefca/findings",
    "/api/tefca/registry/entities",
    "/api/tefca/registry/stats",
    "/api/v1/tefca/cycles",
    "/api/v1/tefca/reports",
    "/api/v1/tefca/priority-cases",
]

WRITE_ENDPOINTS = {
    "import_upload": ("POST", "/api/tefca/entities/upload"),
    "import_csv": ("POST", "/api/tefca/registry/import/csv"),
    "verify_entity": ("POST", f"/api/tefca/registry/entities/{uuid.uuid4()}/verify"),
    "approve_weekly": ("POST", "/api/tefca/reports/weekly"),
}


# ── viewer ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("path", VIEWER_READS)
def test_viewer_can_read_tefca_dashboard(as_role, path):
    """The regression that defines this P0: a viewer reading TEFCA must not 403."""
    r = as_role("viewer")("GET", path)
    assert r.status_code != DENIED, (
        f"viewer denied read access to {path} (got {r.status_code})")


def test_viewer_cannot_import_entities(as_role):
    """Import/verify sit at the contributor floor (QA-1.8: importing a roster is
    data entry, not adjudication), so a viewer is below them and a reviewer is
    above. Opening TEFCA reads to viewer must not have opened its writes."""
    viewer = as_role("viewer")
    for key in ("import_upload", "import_csv", "verify_entity"):
        method, path = WRITE_ENDPOINTS[key]
        r = viewer(method, path)
        assert r.status_code == DENIED, (
            f"viewer was NOT denied {method} {path} (got {r.status_code})")


def test_viewer_cannot_approve(as_role):
    method, path = WRITE_ENDPOINTS["approve_weekly"]
    assert as_role("viewer")(method, path).status_code == DENIED


def test_viewer_can_read_bulletin(as_role):
    """Bulletin's API is open to any authenticated caller (BULLETIN_AUTH_ENABLED
    off), so a viewer must never be denied it. The block was in the UI shell —
    covered by test_bulletin_is_reachable_for_non_admins_in_the_app_shell."""
    r = as_role("viewer")("GET", "/api/v1/bulletin/latest/fcc")
    assert r.status_code != DENIED


# ── reviewer ─────────────────────────────────────────────────────────────────

def test_reviewer_can_access_tefca(as_role):
    reviewer = as_role("reviewer")
    for path in VIEWER_READS:
        assert reviewer("GET", path).status_code != DENIED, f"reviewer denied {path}"


def test_reviewer_can_import_entities(as_role):
    reviewer = as_role("reviewer")
    for key in ("import_upload", "import_csv"):
        method, path = WRITE_ENDPOINTS[key]
        r = reviewer(method, path)
        assert r.status_code != DENIED, (
            f"reviewer denied {method} {path} (got {r.status_code})")


def test_reviewer_can_verify_entities(as_role):
    method, path = WRITE_ENDPOINTS["verify_entity"]
    r = as_role("reviewer")(method, path)
    assert r.status_code != DENIED, f"reviewer denied entity verification ({r.status_code})"


def test_reviewer_can_access_bulletin(as_role):
    assert as_role("reviewer")("GET", "/api/v1/bulletin/latest/fcc").status_code != DENIED


def test_reviewer_cannot_approve_deliverables(as_role):
    """Reviewer stops short of QA approval — the ladder must still have rungs."""
    method, path = WRITE_ENDPOINTS["approve_weekly"]
    assert as_role("reviewer")(method, path).status_code == DENIED


# ── qalead ───────────────────────────────────────────────────────────────────

def test_qalead_can_approve_reviews(as_role):
    qalead = as_role("qalead")
    for method, path in (WRITE_ENDPOINTS["approve_weekly"],
                         ("POST", "/api/tefca/qa/alerts/test")):
        r = qalead(method, path)
        assert r.status_code != DENIED, f"qalead denied {method} {path} ({r.status_code})"


def test_qalead_can_access_qa_endpoints(as_role):
    qalead = as_role("qalead")
    for path in ("/api/tefca/qa/score", "/api/tefca/qa/audit", "/api/tefca/qa/report-gate"):
        assert qalead("GET", path).status_code != DENIED, f"qalead denied {path}"


# ── admin boundary (must NOT regress while opening up non-admins) ────────────

@pytest.mark.parametrize("role", ["viewer", "contributor", "manager", "reviewer",
                                  "senior_analyst", "qalead", "program_manager"])
def test_non_admin_cannot_manage_users(as_role, role):
    caller = as_role(role)
    for method, path in (("GET", "/api/admin/users"),
                         ("POST", "/api/admin/users"),
                         ("GET", "/api/admin/users/pending")):
        r = caller(method, path)
        assert r.status_code == DENIED, (
            f"{role} reached {method} {path} (got {r.status_code}) — user management "
            "must stay admin-only")


def test_admin_retains_full_access(as_role):
    """The fix must not have narrowed admin anywhere."""
    admin = as_role("admin")
    for path in VIEWER_READS + ["/api/admin/users"]:
        assert admin("GET", path).status_code != DENIED, f"admin denied {path}"
    for method, path in WRITE_ENDPOINTS.values():
        assert admin(method, path).status_code != DENIED, f"admin denied {method} {path}"


# ── role assignability (Defect 1) ────────────────────────────────────────────

def test_all_8_roles_assignable_via_admin_api():
    """The admin API must be able to grant every role the authorization layer
    honours. While these two sets disagreed, reviewer/qalead accounts could only be
    created by writing to the database by hand."""
    from app.api.admin_users import VALID_ROLES

    missing = set(ROLE_HIERARCHY) - set(VALID_ROLES)
    assert not missing, f"roles honoured by require_role but not assignable: {sorted(missing)}"
    unknown = set(VALID_ROLES) - set(ROLE_HIERARCHY)
    assert not unknown, f"assignable roles with no privilege level: {sorted(unknown)}"
    assert len(VALID_ROLES) == 8


#: The frontend lives in a SEPARATE git repository, checked out as a sibling of
#: this one. CI checks out only the backend, so on a runner these paths cannot
#: exist and the two tests below died with FileNotFoundError rather than telling
#: anyone anything. Skipping with a named cause is the same choice conftest
#: makes for a missing database: a skip that names its reason is honest, while a
#: failure that only means "the other repo is not here" trains people to ignore
#: a red build.
#:
#: The stronger fix is for CI to check out the frontend repository too, at which
#: point these assertions regain their teeth in CI automatically - this skip
#: disappears on its own the moment the file is present. Doing that needs
#: cross-repository checkout credentials, which is a CI-configuration decision
#: rather than a test one.
FRONTEND_COMPONENTS = (Path(__file__).resolve().parents[2]
                       / "frontend" / "src" / "components")


def _frontend_source(filename: str) -> str:
    path = FRONTEND_COMPONENTS / filename
    if not path.is_file():
        pytest.skip(
            f"{filename} is not in this checkout: the frontend is a separate "
            f"repository and only the backend is checked out here. This test "
            f"asserts on frontend source and cannot run without it.")
    return path.read_text(encoding="utf-8")


def test_frontend_role_picker_offers_every_backend_role():
    """The picker and VALID_ROLES drifting apart is how Defect 1 stayed invisible:
    the UI simply never showed the roles it could not send."""
    src = _frontend_source("UsersAdmin.js")
    block = re.search(r"const ROLES = \[(.*?)\]", src, re.S)
    assert block, "could not locate the ROLES list in UsersAdmin.js"
    offered = set(re.findall(r"'([a-z_]+)'", block.group(1)))
    assert offered == set(ROLE_HIERARCHY), (
        f"picker/backend mismatch — missing {sorted(set(ROLE_HIERARCHY) - offered)}, "
        f"extra {sorted(offered - set(ROLE_HIERARCHY))}")


# ── Defect 3: the UI shell gate ──────────────────────────────────────────────

def test_bulletin_is_reachable_for_non_admins_in_the_app_shell():
    """Defect 3 was pure frontend: canAccess() is `isAdmin || allowed.has(id)`, and
    a new user's allowed_modules is []. Omitting bulletin_intelligence from
    ALWAYS_ALLOWED therefore made bulletin admin-only in the UI while its API was
    open to everyone. Checked here because no JS test runs in CI."""
    src = _frontend_source("AppLayout.js")
    block = re.search(r"const ALWAYS_ALLOWED = \[(.*?)\];", src, re.S)
    assert block, "could not locate ALWAYS_ALLOWED in AppLayout.js"
    ids = set(re.findall(r"'([a-z_]+)'", block.group(1)))
    assert "bulletin_intelligence" in ids, (
        "bulletin_intelligence missing from ALWAYS_ALLOWED — non-admins get the "
        "'Access restricted' screen on /bulletin")


# ── the property that made the P0 possible ───────────────────────────────────

def test_no_tefca_read_endpoint_sits_above_the_viewer_floor():
    """The root-cause shape, asserted directly: a read gated above viewer is
    invisible to the roles the product can actually assign. Router-level floors are
    included, which is what the reviewer-floored router evaded."""
    from app.core.security import ROLE_HIERARCHY as H

    def routes(container, seen=None):
        seen = seen if seen is not None else set()
        if id(container) in seen:
            return
        seen.add(id(container))
        for r in getattr(container, "routes", []):
            if hasattr(r, "dependant"):
                yield r
            else:
                inner = getattr(r, "original_router", None)
                yield from routes(inner if inner is not None else r, seen)

    def deps(d, seen=None):
        seen = seen if seen is not None else set()
        if id(d) in seen:
            return
        seen.add(id(d))
        if d.call is not None:
            yield d.call
        for s in d.dependencies:
            yield from deps(s, seen)

    # Deliberate exceptions, each justified rather than blanket-ignored.
    ALLOWED_ABOVE_VIEWER = {
        "/api/v1/tefca/queue/tier3",  # Bucket-3 escalation queue — senior_analyst by contract
        # Admin-only dry-run planner for the bounded CMS PPEF/Revocation retry.
        # Deliberately above viewer: it is an OPERATIONAL planning surface (which
        # entities a future governed connector test would touch), not entity data
        # a reviewer needs — and the release-governance instruction that created
        # it requires Test-Administrator/admin entitlement explicitly. Output is
        # already sanitized (pseudonymous refs, masked NPIs), so the gate is
        # about who may PLAN retries, not about hiding data.
        "/api/tefca/admin/pecos-retry-plan",
        # IQVIA staging-capacity probe: admin (8). An OPERATIONAL diagnostic for the
        # controlled load, not entity data: it returns only numbers (free space of
        # the container's staging directory, bytes already staged, process and
        # container memory). No path, file name or row value is returned (a test
        # asserts that). The gate is about who may inspect infrastructure
        # capacity, not about hiding data a reviewer needs.
        "/api/tefca/rce/iqvia/staging-capacity",
        # Platform audit trail — qalead (6). This is the ONE TEFCA read that is
        # not entity data: it is every user's authentication history, with their
        # email addresses and source IPs. Level 6 is "QA Lead — audit access, no
        # entity changes", which is precisely this capability. Opening it to
        # viewer would also contradict the rule the viewer role exists to
        # enforce (LOGIN-013: a viewer sees no PII anywhere), so the general
        # principle behind this test argues FOR the exception here rather than
        # against it.
        "/api/tefca/audit-trail",
        # CSV export of reviews — reviewer (4). The route's own summary has
        # always read "contains PII" while admitting viewer(1). Masking the file
        # instead would hand out an evidence artefact that silently differs from
        # the record it claims to be, so this one is a denial rather than a
        # redaction. The equivalent data IS available to a viewer through
        # /api/tefca/reviews, with identifiers masked.
        "/api/tefca/reports/export",
        # QA sweep — qalead (6). Modelled as a GET, but it EXECUTES every QA
        # gate, writes audit rows and can dispatch threshold alert emails. It is
        # an operational action with side effects rather than a dashboard read,
        # and QA-004 specifies that a viewer is denied it. The read-only QA
        # results a viewer legitimately needs remain open: /api/tefca/qa/score,
        # /qa/health, /qa/audit and /qa/evidence-summary are all still viewer.
        "/api/tefca/qa/sweep",
        # QA work queue — qalead (6). Directly analogous to the tier-3 queue
        # above: it is a QA lead's worklist, not entity data, and it names the
        # ANALYST who made each determination. Staff email addresses are the
        # same category the /api/tefca/audit-trail exception turns on
        # (LOGIN-013: a viewer sees no PII anywhere), so the principle behind
        # this test argues for the exception rather than against it. The
        # read-only decision record a viewer legitimately needs stays open:
        # /api/tefca/arc/reviews/{review_id}/history is viewer, and returns the
        # full chain including superseded events.
        "/api/tefca/arc/qa-queue",
        # Release-transition processing barrier — admin (8). An OPERATIONAL
        # release-control surface, not entity data: it returns only the
        # barrier state, the reason, WHO set it (a staff email address — the
        # same LOGIN-013 category the /api/tefca/audit-trail exception turns
        # on) and the verified drain check. That drain check briefly acquires
        # the EXCLUSIVE advisory lock every classification transaction holds
        # in shared mode — a (bounded) interference vector on live
        # processing, which is the /api/tefca/qa/sweep precedent: modelled as
        # a GET, but operationally more than a dashboard read. The barrier's
        # effect is fully visible to every role anyway: a blocked request
        # receives 409 PROCESSING_BARRIER_ACTIVE with a plain-language body.
        "/api/tefca/arc/processing-barrier",
        # Classification-configuration readback — admin (8). The release
        # sequence's step-5 readback: effective rules (which a viewer can
        # already read via /api/tefca/arc/review-rules), the EX-3 producer
        # flag's raw environment value, the flag/component consistency
        # verdict and the barrier status above (same staff-email and
        # drain-probe considerations). Raw runtime environment configuration
        # is infrastructure state, not entity data — the
        # /api/tefca/rce/iqvia/staging-capacity precedent: the gate is about
        # who may inspect release configuration, not about hiding data a
        # reviewer needs.
        "/api/tefca/arc/classification-config",
        # Development-only diagnostic — reviewer (4). This route does not exist
        # in production: app/Tefca/routes.py registers demo_router inside
        # `if settings.is_development:`, and production runs
        # ENVIRONMENT=production. It appears here only when the suite itself is
        # run with a development ENVIRONMENT, which is why this test passed for
        # a long time and then began failing the first time the suite was run
        # against a development-configured environment.
        #
        # The exception is for the DEV-only case; it is not a relaxation of the
        # production rule, which is asserted separately and conclusively by
        # test_demo_router_is_absent_in_production below. Gating a diagnostic
        # that executes the REAL pipeline above viewer is correct, so lowering
        # it to satisfy this test would make the product worse.
        "/api/v1/tefca/demo/validate-sample",
        # ── Delivery workflow remediation (contract 2026-09-17, section 6) ──
        # Reads that return DELIVERED VALUES - a delivered line, its curated
        # copy, its lineage, the Issue Ledger rows, record dispositions, the
        # exception ledger and the per-delivery audit union - sit at reviewer
        # (4). A viewer keeps every read that carries no Government data value:
        # delivery metadata, integrity, runs, reconciliation, the job list, the
        # job detail (whose value-bearing blocks are null for a viewer with
        # `availability = requires_role:reviewer`), the timeline, the dashboard
        # and verification coverage. Same principle as the audit-trail and
        # export exceptions above: the viewer role exists so that a person can
        # follow the work without seeing the identifiers.
        # Delivery processing that follows an analyst decision (2026-11-18) -
        # reviewer (4), the SAME floor as /exceptions and /dispositions listed
        # below, of which these are the companion reads: each row names the
        # finding, the record, the decision taken and the STAFF MEMBER who took
        # it (the LOGIN-013 category the audit-trail exception turns on). A
        # viewer still sees what they need to follow the work: the job detail
        # and the dashboard carry the counts-only summary and the
        # "reconciliation not current" notice at viewer.
        "/api/tefca/rce/disposition-processing/{processing_id}",
        "/api/tefca/rce/deliveries/{intake_id}/disposition-processing",
        "/api/tefca/rce/deliveries/{intake_id}/records",
        "/api/tefca/rce/deliveries/{intake_id}/curated",
        "/api/tefca/rce/curated/{curated_id}/lineage",
        "/api/tefca/rce/deliveries/{intake_id}/issues",
        "/api/tefca/rce/deliveries/{intake_id}/dispositions",
        "/api/tefca/rce/deliveries/{intake_id}/dispositions.csv",
        # ── Reporting-architecture task (2026-10-02): concise-report CSV
        # annexes ── Same floor, same justification, as dispositions.csv
        # immediately above: each is the full-detail CSV behind a table the
        # report now caps at 100 inline rows, not a new category of content.
        "/api/tefca/rce/deliveries/{intake_id}/findings.csv",
        "/api/tefca/rce/deliveries/{intake_id}/identifier-conflicts.csv",
        "/api/tefca/rce/deliveries/{intake_id}/review-records.csv",
        "/api/tefca/rce/deliveries/{intake_id}/exceptions",
        "/api/tefca/rce/deliveries/{intake_id}/audit",
        # ── Reporting-architecture task (2026-10-01): verification drill-down ──
        # Same principle as the delivery-workflow exceptions immediately above:
        # /verification-coverage (plural sources, counts only) stays viewer, but
        # the entity-level list behind ONE (source, outcome) count -- entity
        # name and NPI, a delivered value -- sits at reviewer, same floor as
        # /dispositions and /exceptions right above it.
        "/api/tefca/rce/deliveries/{intake_id}/verification-coverage/{source}/{outcome}",
        "/api/tefca/rce/deliveries/{intake_id}/verification-coverage/{source}/{outcome}/csv",
        # ── SAM public-extract candidates (2026-10-31) ── Same principle,
        # same floor, as the drill-down pair immediately above:
        # /sam-extract (counts + editions only) stays viewer, but the
        # candidate LIST returns entity names and NPIs — delivered values —
        # so it sits at the reviewer/evidence floor like /dispositions,
        # /exceptions and the per-(source,outcome) lists. Not a new access
        # decision.
        "/api/tefca/rce/deliveries/{intake_id}/sam-extract/candidates",
        # ── Review-cycle identity pre-check (2026-11-25) ── A read-only PREVIEW
        # of the program_manager-only POST beside it (which members that cycle
        # could not review for identity reasons). It carries the role of the
        # act it previews: deciding whether and how to run the cycle is the
        # Program Manager's, and the list names delivered references.
        "/api/tefca/workflow/deliveries/{intake_id}/review-cycle/identity-precheck",
        # ── Record comments (2026-11-12) ── Same floor, same principle, as the
        # per-record reads above: the list returns reviewer-authored QA
        # commentary about named records, with the second reviewer's attribution
        # and the importing staff member's email (`imported_by`) - the same
        # staff-identity category the /api/tefca/audit-trail and
        # /api/tefca/arc/qa-queue exceptions turn on (LOGIN-013: a viewer sees no
        # PII anywhere). A viewer keeps every read that carries no such content;
        # the comment WRITE path is qalead (audited 403). A new access decision
        # for reviewers is not made here: reviewer is already the floor for
        # delivered values on this router. Flagged on the PR for confirmation.
        "/api/tefca/rce/deliveries/{intake_id}/comments",
        # ── Supplemental NPI research (2026-11-15) ── Same floor and the same
        # reasoning as the comments read above: the list returns researched NPIs
        # for NAMED delivered records with the researcher's staff email
        # (`researcher`) and the analyst's free-text rationale - the staff-identity
        # category LOGIN-013 keeps from a viewer. The WRITE path is `reviewer`
        # (the analyst floor). No new access decision is made here: reviewer is
        # already the floor for delivered values on this router. Flagged on the
        # PR for confirmation.
        "/api/tefca/rce/deliveries/{intake_id}/supplemental-npi-research",
        # ── IQVIA Release 1 application journey (2026-10-02) ──
        # Snapshot status/progress/reconciliation for a staged licensed
        # extract -- reviewer (4), the SAME floor `source_matching.
        # LICENSED_ACCESS_ROLE` already requires for any licensed-source
        # content (ADR-006). Gated above viewer by that pre-existing,
        # unchanged rule, not a new decision made here: licensed content is
        # served only above the reviewer floor AND only when
        # ENABLE_IQVIA_SOURCES is on (`_require_licensed_access`, checked
        # first by every route in `iqvia_routes.py`). The route returns a
        # snapshot's progress/rejected-row counts, never a raw delivered
        # row value -- same shape of exception as the delivery-workflow
        # reads immediately above, applied to a different source family.
        # Snapshot LIST (2026-10-12, IQ-01): the discovery twin of the entry below,
        # behind the identical gate (`require_role("reviewer")` +
        # `_require_licensed_access`). Returns snapshot metadata and the counters the
        # importer stored (labels, hashes, counts, actor emails) -- never an observation
        # row or any delivered value. Not a new access decision.
        "/api/tefca/rce/iqvia/snapshots",
        "/api/tefca/rce/iqvia/snapshots/{snapshot_id}",
        # 2026-11-30 FLG-07 run totals: the resume checkpoint of the per-record advisory lane, behind the identical
        # gate (`require_role("reviewer")` + `_require_licensed_access`). Returns outcome COUNTS for one run only --
        # no delivered value, no IQVIA row. Not a new access decision.
        "/api/tefca/rce/iqvia/snapshots/{snapshot_id}/flg07-comparison/{run_id}",
        # 2026-10-13 delivery-clarity drafts: the IQVIA inventory status reads the same
        # licensed snapshot rows as snapshot discovery above and shares its gate (reviewer +
        # licensed access); it returns counters and one label only. The per-record exception
        # export returns delivered names, NPIs and finding text per record, so it sits at the
        # reviewer floor like the sibling findings/dispositions exports.
        "/api/tefca/rce/iqvia/source-status",
        "/api/tefca/rce/deliveries/{intake_id}/exception-records.csv",
        # Same rule, same source family, applied to the chunked-upload
        # resume contract added 2026-10-03: `_require_licensed_access` is
        # the first thing this route does too (identical to every other
        # iqvia_routes.py route), so this is the SAME pre-existing
        # ADR-006/reviewer-floor-plus-ENABLE_IQVIA_SOURCES rule as the
        # snapshot-status entry immediately above, not a new access
        # decision. The route returns only chunk-receipt bookkeeping
        # (received/missing counts) -- never a byte of delivered content.
        "/api/tefca/rce/iqvia/uploads/{upload_id}",
        # Read-only rollback REHEARSAL -- program_manager (7), the same floor
        # `scripts/rce_snapshot_rollback.py --apply` already requires. Same
        # reasoning as /api/tefca/admin/pecos-retry-plan above: this is an
        # OPERATIONAL planning surface (what an apply WOULD restore/retire),
        # not entity data a reviewer needs day to day, and it exists
        # specifically so a program manager can rehearse the real operator
        # tool's plan before anyone runs --apply. No apply/mutating route
        # exists at any floor -- see ROL-001..015's root-cause note in
        # app/tefca_registry/rce/delivery_routes.py.
        "/api/tefca/rce/deliveries/{intake_id}/rollback-plan",
        # ── Preflight + analyst workspace (2026-10-03, items 9-10) ──
        # Preflight findings carry the ORIGINAL delivered value of every
        # identifier or field they are about, and the normalization list is
        # original-beside-derived by definition; the workspace consolidates
        # delivered values, Issue Ledger rows and dimension evidence per
        # entity. Same principle as the delivery-workflow exceptions above:
        # reads that return delivered values sit at reviewer (4). The shadow
        # comparison reads stay viewer: buckets, rules and hashes only.
        "/api/tefca/rce/deliveries/{intake_id}/preflight",
        "/api/tefca/rce/preflight-runs/{run_id}/findings",
        "/api/tefca/rce/preflight-runs/{run_id}/normalizations",
        "/api/tefca/rce/deliveries/{intake_id}/workspace",
        # ── Controlled rechecks (2026-10-04) ──
        # The per-entity drill-down of a recheck and its CSV list each
        # targeted organisation by its delivered identifier (rce_org_oid)
        # with its prior and new disposition. Same principle as the
        # preflight findings above and the delivery-workflow drill-downs:
        # a read that returns delivered values sits at reviewer (4). The
        # job-level reads (`/rechecks/{job_id}`, `/deliveries/{intake_id}/
        # rechecks`) carry counts, versions and states only and stay viewer.
        # Found by this test in the 2026-10-04 full regression: the routes
        # were added at the reviewer floor without being listed here.
        # RAISED FOR INDEPENDENT REVIEW as an access decision, not settled
        # by this entry.
        "/api/tefca/rce/rechecks/{job_id}/items",
        "/api/tefca/rce/rechecks/{job_id}/items.csv",
        # ── Pre-merge review Decision 1 (2026-09-16) ──
        # Deprecated legacy aliases for the current /api/reports/* content
        # routes, which the same review raised from viewer to reviewer
        # (`app/reports/routes.py`, tested in `test_report_authorization.py`).
        # Each of these renders or returns the SAME report content — record-
        # level values and delivered evidence — through a different renderer;
        # leaving a deprecated path at viewer would reopen exactly the door
        # the current routes just closed. Same principle as the delivery-
        # workflow exceptions immediately above: a viewer keeps every read
        # that carries no delivered value (the two /api/tefca/reports list
        # routes stay viewer — metadata only, no report_data).
        "/api/tefca/reports/{report_id}",
        "/api/tefca/reports/{report_id}/csv",
        "/api/tefca/reports/{report_id}/pdf",
        "/api/tefca/reports/{report_id}/docx",
        "/api/tefca/reports/{report_id}/download",
        "/api/tefca/priority/{case_id}/report",
    }

    offenders = []
    for r in routes(app):
        path = getattr(r, "path", "")
        if not path.startswith(("/api/v1/tefca", "/api/tefca")):
            continue
        if "GET" not in (getattr(r, "methods", None) or set()):
            continue
        if path in ALLOWED_ABOVE_VIEWER:
            continue
        floors = [H.get(mr, 0) for mr in
                  (getattr(fn, "minimum_role", None) for fn in deps(r.dependant))
                  if mr is not None]
        if floors and max(floors) > H["viewer"]:
            offenders.append((path, max(floors)))

    assert not offenders, (
        "TEFCA GET endpoints gated above viewer: "
        + ", ".join(f"{p} (level {l})" for p, l in sorted(offenders)))


def test_demo_router_is_absent_in_production():
    """The dev-only diagnostic must not exist under production configuration.

    The exception granted above is only defensible if this holds. Asserted
    against the registration CONDITION in the source rather than by importing
    the app twice: `settings` is read at import time, so a second import under
    a patched ENVIRONMENT would return the already-cached module and prove
    nothing. Reading the guard is the honest check available here.

    /api/v1/tefca/demo/validate-sample executes the real pipeline against the
    bundled dataset. If it ever became reachable in production it would be a
    production finding, not a test failure to be waived.
    """
    import inspect

    from app.Tefca import routes as tefca_routes
    from app.core.config import Settings

    source = inspect.getsource(tefca_routes)
    marker = "if settings.is_development:"
    assert marker in source, (
        "the demo router's development-only guard has been removed or renamed; "
        "re-verify that /api/v1/tefca/demo/* cannot be registered in production")

    guard_at = source.index(marker)
    demo_at = source.index('"/validate-sample"')
    assert guard_at < demo_at, (
        "/validate-sample is no longer inside the `if settings.is_development:` "
        "block — it would be registered in production")

    # And the predicate itself must not treat production as development.
    assert not Settings.is_development.fget(
        type("S", (), {"ENVIRONMENT": "production"})())
    assert Settings.is_development.fget(
        type("S", (), {"ENVIRONMENT": "development"})())
