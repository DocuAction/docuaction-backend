"""Managed profile for start revision 20260903_delivery_grants, against a real
disposable PostgreSQL. Skips unless CONV_SUPERUSER_URL is set. Synthetic data only.

The starting database is built from HISTORY, not from today's models: the tree of
commit 4476f25 (whose Alembic head is 20260903_delivery_grants) is exported with
git and its own chain is run, so the early create_all revisions see the models of
that time. The recorded starting ownership model is then applied: docuaction_owner owns the five Area-1 tables and alembic_version,
docuaction_app owns the rest. Tables the chain never creates come from that tree's
own models and startup DDL; five legacy tables with no definition in it are stubs.

A shallow checkout cannot build the fixture and fails (it does not skip).
"""
import datetime
import io
import json
import hashlib
import os
import subprocess
import sys
import tarfile
import time
import uuid

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_prod_convergence_integration import (  # noqa: E402,F401
    SU, REPO, APP_PW, LEGACY_OWNER, MIGRATION_ID, _ALL_ROLES, _eng, _url_as, fixture_db,
    _expect_db_error, _run_sql_as, _owner,
)
from test_prod_managed_migration_integration import (  # noqa: E402
    ENTRA_ADMIN, HEAD, AREA1_FINAL, AREA1_PRESENT, LEGACY_ONLY, _apply_sod_runbook_as_simulated_dba,
    _tables, _version, _candidate_names, REVIEW_COLS, CK,
)

pytestmark = pytest.mark.skipif(not SU, reason="CONV_SUPERUSER_URL not set (needs a superuser test DB)")

OLD_COMMIT = "4476f25"
START = "20260903_delivery_grants"
PROFILE = os.path.join(REPO, "scripts", "prod_managed_profile_20260903.py")
CHAIN_ALTERS = ["rce_curated_records", "tefca_reg_entities", "tefca_entity_contacts", "rce_issues",
                "report_export_jobs", "review_records"]
BULLETIN = [t for t in LEGACY_ONLY if t.startswith("bulletin_")]
STUBS = ["automation_rules", "document_comparisons", "document_patterns", "document_relationships",
         "structured_extractions"]
OWNER_AT_START = sorted(AREA1_PRESENT + ["rce_delivery_jobs", "alembic_version"])
DEFAULT_RATIONALE = ("No active rule matched these results, so the review defaults to B3 for manual "
                     "examination rather than being passed silently.")

_OLD_SCHEMA = r"""
import sys, os
sys.path.insert(0, os.getcwd())
import sqlalchemy as sa
import app.models.database, app.platform_config.models, app.tefca_registry.models  # noqa
import app.tefca_registry.rce.models, app.Tefca.models, app.api.templates, app.api.validation_routes  # noqa
from app.core.database import Base
from app.bulletin_intelligence.bulletin_store import _DDL
from app.Tefca.qa_engine import QA_TABLE_DDL
wanted = set(sys.argv[1].split(","))
engine = sa.create_engine(os.environ["OLD_SYNC_URL"])
with engine.begin() as c:
    Base.metadata.create_all(bind=c, tables=[t for t in Base.metadata.sorted_tables if t.name in wanted])
    for ddl in list(_DDL) + list(QA_TABLE_DDL):
        c.execute(sa.text(ddl))
"""


@pytest.fixture(scope="module")
def old_tree(tmp_path_factory):
    r = subprocess.run(["git", "archive", "--format=tar", OLD_COMMIT, "app", "alembic", "alembic.ini"],
                       cwd=REPO, capture_output=True)
    assert r.returncode == 0, (f"cannot export {OLD_COMMIT} (full history required, fetch-depth: 0): "
                               f"{r.stderr.decode(errors='replace')[:300]}")
    target = tmp_path_factory.mktemp("old_tree")
    with tarfile.open(fileobj=io.BytesIO(r.stdout)) as tar:
        tar.extractall(target, filter="data")
    # That tree imports python-jose, since replaced. Only its import is needed here, never a token operation.
    (target / "jose").mkdir()
    (target / "jose" / "__init__.py").write_text("JWTError = Exception\njwt = jwk = None\n", encoding="utf-8")
    return str(target)


def _old_run(old_tree, url, args):
    env = dict(os.environ, DATABASE_URL=url, OLD_SYNC_URL=url, SECRET_KEY="t" * 64, ALLOWED_HOSTS="*",
               DB_MIGRATION_ROLE="docuaction_owner", DB_APP_ROLE="docuaction_app", PYTHONPATH=old_tree)
    r = subprocess.run([sys.executable, *args], cwd=old_tree, env=env, capture_output=True, text=True)
    assert r.returncode == 0, f"old-tree step failed:\n{r.stdout[-1500:]}\n{r.stderr[-2500:]}"
    return r


def _build(url, old_tree):
    from sqlalchemy import text
    import rehearsal_isolation
    rehearsal_isolation.require_loopback_url(url)      # roles are dropped next: never on a shared server
    eng = _eng(url)
    dbname = url.rsplit("/", 1)[1]
    with eng.begin() as c:
        for r in _ALL_ROLES:
            c.execute(text(f'DROP ROLE IF EXISTS "{r}"'))
        c.execute(text(f"CREATE ROLE {LEGACY_OWNER} LOGIN PASSWORD 'x' NOSUPERUSER CREATEDB CREATEROLE BYPASSRLS"))
        c.execute(text(f"CREATE ROLE docuaction_app LOGIN PASSWORD '{APP_PW}' "
                       "NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS"))
        c.execute(text("CREATE ROLE docuaction_owner NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS"))
        c.execute(text(f"CREATE ROLE {MIGRATION_ID} LOGIN PASSWORD 'x' NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS"))
        c.execute(text(f"CREATE ROLE {ENTRA_ADMIN} LOGIN PASSWORD 'x' NOSUPERUSER NOINHERIT CREATEROLE NOCREATEDB NOBYPASSRLS"))
        c.execute(text(f"GRANT {LEGACY_OWNER} TO {ENTRA_ADMIN}"))
        c.execute(text(f"GRANT docuaction_app TO {LEGACY_OWNER} WITH ADMIN OPTION"))
        c.execute(text(f"GRANT docuaction_owner TO {LEGACY_OWNER} WITH ADMIN OPTION"))
        c.execute(text(f"ALTER SCHEMA public OWNER TO {LEGACY_OWNER}"))
        c.execute(text(f'GRANT CONNECT ON DATABASE "{dbname}" TO docuaction_app'))
        c.execute(text("GRANT USAGE, CREATE ON SCHEMA public TO docuaction_app, docuaction_owner"))
    # 1. the chain, from history, as the owner role. In between, review_records gets the shape it had before
    #    20260831_review_case, so that revision does there what it did originally (it cannot run from empty).
    _old_run(old_tree, url, ["-m", "alembic", "upgrade", "20260830_run_lifecycle"])
    with eng.begin() as c:
        for column in REVIEW_COLS:
            c.execute(text(f'ALTER TABLE public.review_records DROP COLUMN "{column}"'))
        c.execute(text(f'ALTER TABLE public.review_records DROP CONSTRAINT IF EXISTS "{CK}"'))
        c.execute(text("ALTER TABLE public.review_records ALTER COLUMN entity_id SET NOT NULL"))
    _old_run(old_tree, url, ["-m", "alembic", "upgrade", "head"])
    with eng.connect() as c:
        assert _version(c) == [START], "the historical tree must stop exactly at the start revision"
    # 2. what application startup of that time created
    wanted = _candidate_names() | {"report_export_jobs", "rce_delivery_jobs", "output_templates", "validation_queue"}
    _old_run(old_tree, url, ["-c", _OLD_SCHEMA, ",".join(sorted(wanted))])
    with eng.begin() as c:
        for t in STUBS:
            c.execute(text(f'CREATE TABLE IF NOT EXISTS public."{t}" (id uuid primary key, note text)'))
        # 3. the recorded ownership model
        for t in _tables(c):
            if t not in OWNER_AT_START:
                c.execute(text(f'ALTER TABLE public."{t}" OWNER TO docuaction_app'))
        c.execute(text("ALTER TABLE public.alembic_version OWNER TO docuaction_owner"))
        # recorded state, not produced by the chain: the application may read and append the Area-1 tables
        for t in AREA1_PRESENT:
            c.execute(text(f'GRANT SELECT, INSERT ON public."{t}" TO docuaction_app'))
        for obj in ("VIEW review_effective_determination", "FUNCTION review_event_enforce_sod()"):
            c.execute(text(f"ALTER {obj} OWNER TO docuaction_app"))
    _seed(eng)
    with eng.connect() as c:
        tables = _tables(c)
        assert len(tables) == 95, (len(tables), sorted(tables))
        assert sorted(t for t, o in tables.items() if o == "docuaction_owner") == OWNER_AT_START
        assert sum(1 for o in tables.values() if o == "docuaction_app") == 89
    return eng


def _seed(eng):
    from sqlalchemy import text
    with eng.begin() as c:
        c.execute(text(
            "insert into users (id,tenant_id,email,password_hash,full_name,company,role,plan,allowed_modules,"
            "is_active,is_verified,status,created_at,updated_at,last_active_at) values "
            "(:i,'t','u@synthetic.invalid','x','U','C','viewer','free','[]'::json,true,true,'active',now(),now(),now())"),
            {"i": str(uuid.uuid4())})
        c.execute(text("insert into audit_logs (id,tenant_id,action,created_at) values (:i,'t','seed',now())"),
                  {"i": str(uuid.uuid4())})
        c.execute(text("insert into bulletin_recipients (id,agency_id,email,active) values ('r1','a','r@synthetic.invalid',true)"))
        c.execute(text("insert into bulletin_articles (article_id,agency_id,data) values ('a1','a','{}')"))
        c.execute(text("insert into bulletin_delivery_log (id,agency_id,result) values ('d1','a','sent')"))
        entity = str(uuid.uuid4())
        c.execute(text("insert into tefca_reg_entities (id, name, entity_level, entity_type) "
                       "values (:e, 'Synthetic Entity', 'L1', 'synthetic')"), {"e": entity})
        # one row the 20261030 backfill must update (and audit), one it must not
        for rid, rationale in (("REV-DEFAULT", DEFAULT_RATIONALE), ("REV-OTHER", "decided by an analyst")):
            c.execute(text("insert into review_records (id, review_id, entity_id, classification_bucket, "
                           "classification_rationale) values (:i,:r,:e,'B3',:w)"),
                      {"i": str(uuid.uuid4()), "r": rid, "e": entity, "w": rationale})


def _now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run(url, *args, ok=True, env_extra=None):
    env = dict(os.environ, DATABASE_URL=url, SECRET_KEY="t" * 64, ALLOWED_HOSTS="*", CONV_ADMIN_ROLE=LEGACY_OWNER)
    env.pop("DB_MIGRATION_LOCK_TIMEOUT", None)
    env.update(env_extra or {})
    if "--target-revision" not in args:
        args = (*args, "--target-revision", HEAD)
    r = subprocess.run([sys.executable, PROFILE, *args], cwd=REPO, env=env, capture_output=True, text=True)
    if ok:
        assert r.returncode == 0, f"profile step failed:\n{r.stdout[-2000:]}\n{r.stderr[-2500:]}"
    else:
        assert r.returncode != 0, f"step must have been refused:\n{r.stdout[-2000:]}"
    return r.stdout + r.stderr


def _prepare(fixture_db, restore_point=None):
    return _run(_url_as(fixture_db, ENTRA_ADMIN), "--managed-prepare", "--i-understand-prepare-writes",
                "--restore-point", restore_point or _now(), "--bootstrap-as-role", LEGACY_OWNER)


def _migrate(fixture_db, ok=True, env_extra=None):
    return _run(_url_as(fixture_db, MIGRATION_ID), "--managed-migrate", "--i-understand-migration-writes", ok=ok,
                env_extra=env_extra)


def _resume(fixture_db, current, ok=True):
    return _run(_url_as(fixture_db, MIGRATION_ID), "--managed-resume", "--i-understand-migration-writes",
                "--expected-current", current, ok=ok)


def _owner_step(fixture_db, step, ack, ok=True):
    return _run(_url_as(fixture_db, ENTRA_ADMIN), step, ack, "--bootstrap-as-role", LEGACY_OWNER, ok=ok)


def _finalize(fixture_db, ok=True):
    return _owner_step(fixture_db, "--finalize", "--i-understand-finalize-writes", ok=ok)


def _abort(fixture_db, ok=True):
    return _owner_step(fixture_db, "--abort-prepare", "--i-understand-abort-writes", ok=ok)


def _sql(eng, statement, **params):
    from sqlalchemy import text
    with eng.begin() as c:
        r = c.execute(text(statement), params)
        return r.fetchall() if r.returns_rows else None


def _grants_to_owner_role(su):
    """Explicit ACL entries of docuaction_owner on the schema and on the tables PREPARE grants on."""
    return sorted(tuple(r) for r in _sql(su, """
        select 'schema', a.privilege_type from pg_namespace n cross join lateral aclexplode(n.nspacl) a
         where n.nspname = 'public' and a.grantee = to_regrole('docuaction_owner')
        union all
        select c.relname, a.privilege_type from pg_class c cross join lateral aclexplode(c.relacl) a
         where c.relnamespace = 'public'::regnamespace and a.grantee = to_regrole('docuaction_owner')
           and c.relname in ('audit_logs','tefca_entity_versions','tefca_entity_relationships','tefca_reg_audit_log')"""))


def _record(su):
    raw = _sql(su, "select obj_description(to_regclass('public.alembic_version'), 'pg_class')")[0][0]
    return json.loads(raw) if raw else None


def _map_migration_identity(su):
    from sqlalchemy import text
    with su.connect() as c:
        c.execution_options(isolation_level="AUTOCOMMIT").execute(text(f"GRANT docuaction_owner TO {MIGRATION_ID}"))


def _checksums(su, tables):
    """(rows, order-independent digest) over the columns that exist now. Never row contents."""
    from sqlalchemy import text
    out = {}
    with su.connect() as c:
        for t, cols in tables.items():
            listed = ", ".join(f'"{x}"' for x in cols)
            out[t] = tuple(c.execute(text(
                f'select count(*), coalesce(sum(hashtextextended(r::text, 0)::numeric), 0) '
                f'from (select {listed} from public."{t}") r')).first())
    return out


def _columns_by_table(su):
    rows = _sql(su, "select c.relname, a.attname from pg_class c join pg_attribute a on a.attrelid=c.oid "
                    "where c.relnamespace='public'::regnamespace and c.relkind='r' and a.attnum>0 "
                    "and not a.attisdropped order by 1, a.attnum")
    out = {}
    for table, column in rows:
        out.setdefault(table, []).append(column)
    return out


def _privileges(su, table):
    return {p for p in ("SELECT", "INSERT", "UPDATE", "DELETE")
            if _sql(su, "select has_table_privilege('docuaction_app', to_regclass(:t), :p)",
                    t=f"public.{table}", p=p)[0][0]}


def test_unprepared_database_fails_closed(fixture_db, old_tree):
    su = _build(fixture_db, old_tree)
    admin = _url_as(fixture_db, ENTRA_ADMIN)
    _map_migration_identity(su)
    # before the DBA step: refused, nothing written
    out = _run(admin, "--managed-prepare", "--bootstrap-as-role", LEGACY_OWNER, ok=False)
    assert "SOD_DB_OWNERSHIP_PREREQUISITE" in out, out[-800:]
    _apply_sod_runbook_as_simulated_dba(fixture_db)
    out = _run(admin, "--managed-prepare", "--bootstrap-as-role", LEGACY_OWNER)
    assert "gate PASSED" in out and "DRY-RUN" in out, out[-800:]
    # without PREPARE the managed migrate refuses at the gate
    assert "run --managed-prepare first" in _migrate(fixture_db, ok=False)
    # ...and the gate is not the only barrier: the bare chain itself cannot proceed
    env = dict(os.environ, DATABASE_URL=_url_as(fixture_db, MIGRATION_ID), SECRET_KEY="t" * 64, ALLOWED_HOSTS="*",
               DB_MIGRATION_ROLE="docuaction_owner", DB_APP_ROLE="docuaction_app")
    r = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=REPO, env=env,
                       capture_output=True, text=True)
    assert r.returncode != 0 and "must be owner" in (r.stdout + r.stderr), r.stderr[-1500:]
    with su.connect() as c:
        assert _version(c) == [START]
        assert sorted(t for t, o in _tables(c).items() if o == "docuaction_owner") == \
            sorted(OWNER_AT_START + ["review_decision_events"])
    # the 20260829 profile still refuses this database
    from test_prod_convergence_integration import _run_conv
    rr = _run_conv(admin, "--managed-prepare", "--bootstrap-as-role", LEGACY_OWNER, expect_ok=False)
    assert rr.returncode != 0 and "REFUSED (managed gate)" in (rr.stdout + rr.stderr)


def test_gate_refuses_each_deviation(fixture_db, old_tree):
    su = _build(fixture_db, old_tree)
    _apply_sod_runbook_as_simulated_dba(fixture_db)
    _map_migration_identity(su)
    _prepare(fixture_db)

    def refused(needle):
        out = _migrate(fixture_db, ok=False)
        assert "REFUSED (managed gate 20260903)" in out and needle in out, (needle, out[-900:])

    def deviation(needle, break_sql, restore_sql):
        _sql(su, break_sql)
        refused(needle)
        _sql(su, restore_sql)

    deviation("requires exactly", "update alembic_version set version_num='20260902_delivery_jobs'",
              f"update alembic_version set version_num='{START}'")
    deviation("AHEAD of the start revision", "update alembic_version set version_num='20260915_curated_text_columns'",
              f"update alembic_version set version_num='{START}'")
    deviation("lacks REFERENCES on audit_logs", "revoke references on audit_logs from docuaction_owner",
              "grant references on audit_logs to docuaction_owner")
    deviation("lacks INSERT on tefca_reg_audit_log", "revoke insert on tefca_reg_audit_log from docuaction_owner",
              "grant insert on tefca_reg_audit_log to docuaction_owner")
    deviation("lacks UPDATE on rce_issues", "revoke update on rce_issues from docuaction_app",
              "grant update on rce_issues to docuaction_app")
    deviation("expected exactly SELECT and INSERT", "grant update on review_decision_events to docuaction_app",
              "revoke update on review_decision_events from docuaction_app")
    deviation("already exist on rce_issues", "alter table rce_issues add column build_sha varchar(40)",
              "alter table rce_issues drop column build_sha")
    deviation("already present before the chain", "create table usps_call_quota (id int); "
              "alter table usps_call_quota owner to docuaction_app", "drop table usps_call_quota")
    deviation("legacy-only table set differs", "create table surprise (id int); alter table surprise owner to docuaction_app",
              "drop table surprise")
    deviation("lacks SELECT on rce_ingestion_runs", "revoke select on rce_ingestion_runs from docuaction_app",
              "grant select on rce_ingestion_runs to docuaction_app")
    deviation("invalid index(es) exist", "update pg_index set indisvalid=false where indexrelid='public.alembic_version_pkc'::regclass",
              "update pg_index set indisvalid=true where indexrelid='public.alembic_version_pkc'::regclass")
    deviation("owned by neither", f"alter table documents owner to {LEGACY_OWNER}",
              "alter table documents owner to docuaction_app")
    ledger = _comment(su)
    _set_comment(su, None)
    refused("found: none")
    _set_comment(su, "something else")
    refused("not an intact PREPARE record")
    _set_comment(su, ledger)
    deviation("default table privileges", "alter default privileges for role docuaction_owner grant update on tables to docuaction_app",
              "alter default privileges for role docuaction_owner revoke update on tables from docuaction_app")
    # a different start revision cannot be talked into this profile
    out = _run(_url_as(fixture_db, MIGRATION_ID), "--managed-migrate", "--expected-revision",
               "20260829_report_artifacts", ok=False)
    assert "only starts at" in out
    # every restore is complete: the gate passes again, and still nothing ran
    assert "gate PASSED" in _run(_url_as(fixture_db, MIGRATION_ID), "--managed-migrate")
    with su.connect() as c:
        assert _version(c) == [START]


def _check_snapshot_writer(su, app_url):
    """The one thing the later target adds for the application; with the earlier target it must not have it."""
    intake = str(uuid.uuid4())
    _sql(su, "insert into rce_source_intakes (id, original_filename, storage_path, sha256, file_size_bytes, headers, "
             "schema_fingerprint, source_metadata) values (:i, 'synthetic.txt', 'synthetic', :h, 1, "
             "cast('[]' as jsonb), :h, jsonb_build_object('origin', 'synthetic'))", i=intake, h="a" * 64)
    lock = f"SELECT id FROM rce_source_intakes WHERE id = '{intake}' FOR UPDATE"
    write = ("UPDATE rce_source_intakes SET source_metadata = source_metadata || "
             f"jsonb_build_object('snapshot_date', '2026-11-30') WHERE id = '{intake}'")
    if HEAD == "20261205_usps_call_quota":
        _expect_db_error(lambda: _run_sql_as(app_url, write), "permission denied")
        _expect_db_error(lambda: _run_sql_as(app_url, lock), "permission denied")
        return
    _run_sql_as(app_url, lock)
    # OPEN ITEM, asserted as it stands (not fixed by this profile; owner/DBA decision). The older audit trigger on
    # this table is SECURITY DEFINER as docuaction_owner, but in the recorded ownership model the application owns
    # area1_mutation_log, so the owner role cannot write the audit row and the new write is refused.
    assert _sql(su, "select proowner::regrole::text, (select relowner::regrole::text from pg_class "
                    "where oid = 'public.area1_mutation_log'::regclass), "
                    "has_table_privilege('docuaction_owner', 'public.area1_mutation_log', 'INSERT') "
                    "from pg_proc where proname = 'area1_log_mutation'") == [
        ("docuaction_owner", "docuaction_app", False)]
    _expect_db_error(lambda: _run_sql_as(app_url, write), "permission denied for table area1_mutation_log")
    print("OPEN: snapshot-date write refused by the audit-log ownership; confirmed")
    # one change only, as a DBA would make it, to confirm the cause; undone nowhere: the database is disposable
    _sql(su, "grant insert on public.area1_mutation_log to docuaction_owner")
    _sql(su, "grant usage on sequence public.area1_mutation_log_id_seq to docuaction_owner")
    _run_sql_as(app_url, write)
    wipe = f"UPDATE rce_source_intakes SET source_metadata = jsonb_build_object() WHERE id = '{intake}'"
    _expect_db_error(lambda: _run_sql_as(app_url, wipe), "only the snapshot-date keys")
    _expect_db_error(lambda: _run_sql_as(app_url, "UPDATE rce_source_intakes SET delivery_label = 'x'"),
                     "permission denied")


def test_prepare_migrate_finalize_end_to_end(fixture_db, old_tree):
    from sqlalchemy import text
    su = _build(fixture_db, old_tree)
    _apply_sod_runbook_as_simulated_dba(fixture_db)
    _map_migration_identity(su)
    app_url = _url_as(fixture_db, "docuaction_app", pw=APP_PW)
    before_columns = _columns_by_table(su)
    unchanged = {t: c for t, c in before_columns.items() if t not in ("alembic_version", "tefca_reg_audit_log")}
    unchanged["review_records"] = [c for c in unchanged["review_records"]
                                   if c not in ("classification_rule", "classification_rule_version")]
    before = _checksums(su, unchanged)

    # a grant that already exists must survive FINALIZE
    _sql(su, "grant references on audit_logs to docuaction_owner")
    grants_before = _grants_to_owner_role(su)

    restore_point = _now()
    out = _prepare(fixture_db, restore_point)
    assert "MANAGED PREPARE COMPLETE" in out and f"for the chain={CHAIN_ALTERS}" in out, out[-900:]
    first = _record(su)
    assert first["restore_point"] == restore_point and "references:audit_logs" not in first["added"], first
    assert {"insert:tefca_reg_audit_log", "references:tefca_entity_versions"} <= set(first["added"]), first
    assert "for the chain=[]" in _prepare(fixture_db), "PREPARE is idempotent"
    assert _record(su) == first, "a repeat keeps the first restore point and the full list of what was added"
    for t in CHAIN_ALTERS:      # the application keeps working during the window
        assert _privileges(su, t) == {"SELECT", "INSERT", "UPDATE", "DELETE"}, t

    # why the application must not restart with startup schema mutation on during the window
    _expect_db_error(lambda: _run_sql_as(
        app_url, "ALTER TABLE tefca_reg_entities ADD COLUMN IF NOT EXISTS confidence_score double precision"),
        "must be owner")
    out = _migrate(fixture_db)
    assert "MANAGED MIGRATE COMPLETE" in out and "lock_timeout for the chain: 60s" in out, out[-1200:]
    assert f"recorded restore point: {restore_point}" in out
    assert f"second upgrade head: NO-OP (version={HEAD}, heads=1, pending=0)" in out
    assert "the chain missed" not in out, "every table must come from the chain"
    assert "already at head" in _migrate(fixture_db, ok=False)
    assert "ABORT only while" in _abort(fixture_db, ok=False)

    # a failed verification changes nothing at all: no ownership, grant or record
    with su.connect() as c:
        owned_at_head = _tables(c)
    grants_at_head, record_at_head = _grants_to_owner_role(su), _record(su)
    _sql(su, "grant delete on rce_delivery_jobs to docuaction_app")
    out = _finalize(fixture_db, ok=False)
    assert "nothing was changed" in out and "DELETE on protected table rce_delivery_jobs" in out, out[-900:]
    with su.connect() as c:
        assert _tables(c) == owned_at_head
    assert _grants_to_owner_role(su) == grants_at_head
    failed = _record(su)
    assert failed["state"] == "VERIFICATION_FAILED" and "DELETE" in failed["failure"][0], failed
    for key in ("operation_id", "restore_point", "added", "ownership"):
        assert failed[key] == record_at_head[key], key
    _sql(su, "revoke delete on rce_delivery_jobs from docuaction_app")

    # a table the chain failed to create is an error, never silently created
    sys.path.insert(0, os.path.join(REPO, "scripts"))
    import prod_managed_profile_20260903 as profile
    with su.connect() as c:
        transaction = c.begin()
        c.execute(text("alter table usps_call_quota rename to usps_call_quota_hidden"))
        with pytest.raises(SystemExit, match="the chain did not create: .*usps_call_quota"):
            profile.verify_chain_result(c)
        assert "usps_call_quota" not in _tables(c)
        transaction.rollback()

    out = _finalize(fixture_db)
    assert "FINALIZE COMPLETE" in out and "post-finalize verification" in out, out[-900:]
    with su.connect() as c:
        owned_after_first = _tables(c)
    again = _finalize(fixture_db)
    assert "FINALIZE COMPLETE" in again and "FINALIZE applied: 0 non-Area-1 tables" in again, again[-900:]

    with su.connect() as c:
        final = _tables(c)
        assert final == owned_after_first and _version(c) == [HEAD]
        assert sorted(t for t, o in final.items() if o == "docuaction_owner") == \
            sorted(set(AREA1_FINAL + ["alembic_version", "review_decision_events"]))
        for t in CHAIN_ALTERS + BULLETIN:
            assert final[t] == "docuaction_app", t

    # exact runtime privileges on every owner-owned table
    read_only = {"alembic_version", "rce_source_policies"}
    updatable = {"rce_delivery_stage_events", "rce_delivery_jobs", "rce_disposition_followups",
                 "iqvia_snapshot_reconciliation", "usps_call_quota"}
    for t in AREA1_FINAL + ["alembic_version", "review_decision_events"]:
        want = {"SELECT"} if t in read_only else {"SELECT", "INSERT"} | ({"UPDATE"} if t in updatable else set())
        assert _privileges(su, t) == want, (t, _privileges(su, t))
    assert not _sql(su, "select has_table_privilege('docuaction_owner','tefca_reg_audit_log','INSERT')")[0][0]
    assert _grants_to_owner_role(su) == grants_before, "exactly what PREPARE added is removed"
    done = _record(su)
    assert done["state"] == "FINALIZED" and done["restore_point"] == restore_point, done
    assert done["operation_id"] == first["operation_id"]

    # data: every pre-existing row and value is intact; the backfill did exactly its one row
    assert _checksums(su, unchanged) == before
    assert _sql(su, "select classification_rule from review_records order by review_id") == \
        [("DEFAULT-UNMATCHED",), (None,)]
    assert _sql(su, "select count(*) from tefca_reg_audit_log where action='classification_provenance_backfill'") == [(1,)]

    # the application, as itself
    with _eng(app_url).begin() as c:
        c.execute(text("select version_num from alembic_version"))
        c.execute(text("update tefca_reg_entities set name = repeat('n', 600)"))
        c.execute(text("update review_records set assigned_at = now()"))
        c.execute(text("insert into audit_logs (id,tenant_id,action,created_at) values (:i,'t','app',now())"),
                  {"i": str(uuid.uuid4())})
        c.execute(text("insert into report_export_jobs (id,identity,export_type,source_intake_id,classification,"
                       "generator_version,requested_by,report_type) values (:i,'x','x',:s,'x','x','x','x')"),
                  {"i": str(uuid.uuid4()), "s": str(uuid.uuid4())})
        for t in BULLETIN:
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert c.execute(text("select has_table_privilege(:t,:p)"), {"t": t, "p": privilege}).scalar(), (t, privilege)
        c.execute(text("update bulletin_recipients set active = true where id = 'r1'"))
        c.execute(text("insert into bulletin_delivery_log (id,agency_id,result) values ('d2','a','sent')"))
        c.execute(text("delete from bulletin_delivery_log where id = 'd2'"))
        # Bulletin runs its own DDL on every start; ADD COLUMN IF NOT EXISTS needs ownership.
        sys.path.insert(0, REPO)
        from app.bulletin_intelligence.bulletin_store import _DDL
        for ddl in _DDL:
            c.execute(text(ddl))
    _expect_db_error(lambda: _run_sql_as(app_url, "UPDATE review_decision_events SET rationale = rationale"),
                     "permission denied")
    _expect_db_error(lambda: _run_sql_as(app_url, "DELETE FROM rce_delivery_jobs"), "permission denied")
    _expect_db_error(lambda: _run_sql_as(app_url, "SET ROLE docuaction_owner"), "permission denied", "cannot")

    _check_snapshot_writer(su, app_url)

    # the previous application's tables are all still readable with its column lists
    readable = r"""
import sys, os
sys.path.insert(0, os.getcwd())
import sqlalchemy as sa
import app.models.database, app.platform_config.models, app.tefca_registry.models  # noqa
import app.tefca_registry.rce.models, app.Tefca.models  # noqa
from app.core.database import Base
engine = sa.create_engine(os.environ["OLD_SYNC_URL"])
with engine.connect() as c:
    existing = set(sa.inspect(c).get_table_names())
    for t in Base.metadata.sorted_tables:
        if t.name in existing:
            c.execute(sa.select(t).limit(0))
"""
    _old_run(old_tree, app_url, ["-c", readable])


def test_abort_and_finalize_guard_before_head(fixture_db, old_tree):
    su = _build(fixture_db, old_tree)
    _apply_sod_runbook_as_simulated_dba(fixture_db)
    with su.connect() as c:
        start = _tables(c)
    grants_before = _grants_to_owner_role(su)
    admin = _url_as(fixture_db, ENTRA_ADMIN)
    for restore in ([], ["--restore-point", "2020-01-01T00:00:00Z"]):
        out = _run(admin, "--managed-prepare", "--i-understand-prepare-writes", "--bootstrap-as-role", LEGACY_OWNER,
                   *restore, ok=False)
        assert "--restore-point" in out
    with su.connect() as c:
        assert _tables(c) == start
    _prepare(fixture_db)
    assert "FINALIZE requires the database at head" in _finalize(fixture_db, ok=False)
    with su.connect() as c:
        assert _owner(c, "review_records") == "docuaction_owner", "a refused FINALIZE changes nothing"
    assert "ABORT COMPLETE" in _abort(fixture_db)
    assert "ABORT COMPLETE" in _abort(fixture_db), "ABORT is idempotent"
    with su.connect() as c:
        assert _tables(c) == start and _version(c) == [START]
    assert _grants_to_owner_role(su) == grants_before and _record(su)["state"] == "ABORTED"
    earlier = _record(su)["operation_id"]
    _prepare(fixture_db)
    assert _record(su)["state"] == "PREPARED" and _record(su)["operation_id"] != earlier


def _plant_index(fixture_db, name):
    """An index that already has the name a later revision creates: that revision then fails."""
    from sqlalchemy import text
    with _eng(_url_as(fixture_db, MIGRATION_ID)).begin() as c:
        c.execute(text("SET ROLE docuaction_owner"))
        c.execute(text(f"CREATE INDEX {name} ON public.rce_ingestion_runs (id)"))


def _ready(fixture_db, old_tree):
    su = _build(fixture_db, old_tree)
    _apply_sod_runbook_as_simulated_dba(fixture_db)
    _map_migration_identity(su)
    _prepare(fixture_db)
    return su


def _assert_stopped(fixture_db, su, revision):
    with su.connect() as c:
        assert _version(c) == [revision]
    assert "FINALIZE requires the database at head" in _finalize(fixture_db, ok=False)
    assert "AHEAD of the start revision" in _migrate(fixture_db, ok=False)
    assert "ABORT only while" in _abort(fixture_db, ok=False)
    other = [r for r in ("20261008_record_check_results", "20261030_default_routing_prov") if r != revision][0]
    assert "but --expected-current is" in _resume(fixture_db, other, ok=False)
    record = _record(su)
    assert record["state"] == "STOPPED" and record["stopped_at"] == revision, record


def _resume_and_finish(fixture_db, su, revision):
    out = _resume(fixture_db, revision)
    assert "MANAGED RESUME COMPLETE" in out and "recorded restore point" in out, out[-1500:]
    assert "FINALIZE COMPLETE" in _finalize(fixture_db)
    with su.connect() as c:
        assert _version(c) == [HEAD]
        for t in CHAIN_ALTERS:
            assert _owner(c, t) == "docuaction_app"
    assert _sql(su, "select count(*) from pg_index where not indisvalid") == [(0,)]
    assert _sql(su, "select count(*) from tefca_reg_audit_log "
                    "where action='classification_provenance_backfill'") == [(1,)]


def test_failure_before_the_first_commit_returns_to_the_start(fixture_db, old_tree):
    su = _ready(fixture_db, old_tree)
    _plant_index(fixture_db, "ix_rce_delivery_stage_events_job_id")
    _migrate(fixture_db, ok=False)
    with su.connect() as c:
        assert _version(c) == [START]
    assert "--managed-resume needs --expected-current" in _resume(fixture_db, START, ok=False)
    assert "FINALIZE requires the database at head" in _finalize(fixture_db, ok=False)
    assert "ABORT COMPLETE" in _abort(fixture_db)


def test_concurrent_index_lock_timeout_is_resumable(fixture_db, old_tree):
    """An older open transaction makes the concurrent build exceed lock_timeout and leaves an INVALID index."""
    from sqlalchemy import text
    su = _ready(fixture_db, old_tree)
    holder = _eng(fixture_db).connect().execution_options(isolation_level="REPEATABLE READ")
    try:
        holder.execute(text("select count(*) from users"))
        out = _migrate(fixture_db, ok=False, env_extra={"DB_MIGRATION_LOCK_TIMEOUT": "3s"})
        assert "lock timeout" in out, out[-1500:]
    finally:
        holder.close()
    assert _sql(su, "select count(*) from pg_index where not indisvalid")[0][0] >= 1
    _assert_stopped(fixture_db, su, "20261008_record_check_results")
    _resume_and_finish(fixture_db, su, "20261008_record_check_results")


@pytest.mark.parametrize("index,stops_at", [
    ("ix_iqvia_assess_snapshot", "20261008_record_check_results"),      # between the two concurrent builds
    ("ix_rce_disp_followup_intake", "20261030_default_routing_prov"),   # after both
])
def test_failure_after_a_commit_is_resumable(fixture_db, old_tree, index, stops_at):
    su = _ready(fixture_db, old_tree)
    _plant_index(fixture_db, index)
    _migrate(fixture_db, ok=False)
    _assert_stopped(fixture_db, su, stops_at)
    _sql(su, f"drop index public.{index}")
    _resume_and_finish(fixture_db, su, stops_at)


def test_only_one_writing_step_at_a_time(fixture_db, old_tree):
    from sqlalchemy import text
    su = _ready(fixture_db, old_tree)
    holder = _eng(fixture_db).connect().execution_options(isolation_level="AUTOCOMMIT")
    try:
        assert holder.execute(text("select pg_try_advisory_lock(hashtext('docuaction.managed_migration'))")).scalar()
        for refused in (_migrate(fixture_db, ok=False), _abort(fixture_db, ok=False),
                        _finalize(fixture_db, ok=False), _resume(fixture_db, "20261008_record_check_results", ok=False)):
            assert "holds the lock" in refused, refused[-800:]
        with su.connect() as c:
            assert _version(c) == [START]
            assert _owner(c, "review_records") == "docuaction_owner"
    finally:
        holder.execute(text("select pg_advisory_unlock_all()"))     # close() only returns it to the pool
        holder.close()
    assert "MANAGED MIGRATE COMPLETE" in _migrate(fixture_db)
    # head reached, but something the chain should have left is missing: FINALIZE refuses and changes nothing
    _sql(su, "alter table public.report_export_jobs rename column report_type to report_type_x")
    assert "post-chain verification" in _finalize(fixture_db, ok=False)
    with su.connect() as c:
        assert _owner(c, "review_records") == "docuaction_owner"
    _sql(su, "alter table public.report_export_jobs rename column report_type_x to report_type")
    assert "FINALIZE COMPLETE" in _finalize(fixture_db)


def _comment(su):
    return _sql(su, "select obj_description(to_regclass('public.alembic_version'), 'pg_class')")[0][0]


def _set_comment(su, value):
    literal = "null" if value is None else "'" + value.replace("'", "''") + "'"
    with su.connect() as c:
        c.exec_driver_sql(f"comment on table public.alembic_version is {literal}".replace("%", "%%"))
        c.commit()


def _state_of_world(su):
    with su.connect() as c:
        return _tables(c), _version(c), _grants_to_owner_role(su), _comment(su)


def test_resume_never_infers_the_revision(fixture_db, old_tree):
    su = _ready(fixture_db, old_tree)
    before = _state_of_world(su)
    migration = _url_as(fixture_db, MIGRATION_ID)
    for extra in ([], ["--expected-current", START], ["--expected-current", HEAD]):
        out = _run(migration, "--managed-resume", "--i-understand-migration-writes", *extra, ok=False)
        assert "--expected-current" in out, out[-800:]
    out = _run(migration, "--managed-migrate", "--i-understand-migration-writes",
               "--expected-current", "20261008_record_check_results", ok=False)
    assert "only applies to --managed-resume" in out
    assert "but --expected-current is" in _resume(fixture_db, "20261008_record_check_results", ok=False)
    assert _state_of_world(su) == before


def test_restore_point_in_the_future_or_not_utc_is_refused(fixture_db, old_tree):
    su = _build(fixture_db, old_tree)
    _apply_sod_runbook_as_simulated_dba(fixture_db)
    before = _state_of_world(su)
    ahead = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=4)
    for bad, reason in ((ahead.strftime("%Y-%m-%dT%H:%M:%SZ"), "in the future or older than 24 hours"),
                        ("2026-01-01T00:00:00+02:00", "must be an ISO 8601 UTC time"),
                        ("2026-01-01T00:00:00", "must be an ISO 8601 UTC time")):
        out = _run(_url_as(fixture_db, ENTRA_ADMIN), "--managed-prepare", "--i-understand-prepare-writes",
                   "--restore-point", bad, "--bootstrap-as-role", LEGACY_OWNER, ok=False)
        assert reason in out, out[-800:]
    assert _state_of_world(su) == before


def test_a_damaged_ledger_is_never_rebuilt(fixture_db, old_tree):
    su = _ready(fixture_db, old_tree)
    ledger = json.loads(_comment(su))
    partial = {k: v for k, v in ledger.items() if k != "ownership"}
    edited = dict(ledger, restore_point="2026-01-01T00:00:00Z")      # digest no longer matches
    for damaged, needle in ((None, "no active PREPARE record"), (json.dumps(partial), "not an intact PREPARE"),
                            (json.dumps(edited), "not an intact PREPARE"), ("{}", "not an intact PREPARE"),
                            ("a note", "not an intact PREPARE")):
        _set_comment(su, damaged)
        before = _state_of_world(su)
        for out in (_run(_url_as(fixture_db, ENTRA_ADMIN), "--managed-prepare", "--i-understand-prepare-writes",
                         "--restore-point", _now(), "--bootstrap-as-role", LEGACY_OWNER, ok=False),
                    _abort(fixture_db, ok=False)):
            assert needle in out, (damaged, out[-800:])
        _migrate(fixture_db, ok=False)
        assert _state_of_world(su) == before, damaged
    _set_comment(su, json.dumps(ledger, sort_keys=True))
    assert "ABORT COMPLETE" in _abort(fixture_db)


def test_abort_refuses_when_ownership_drifted(fixture_db, old_tree):
    su = _ready(fixture_db, old_tree)
    _sql(su, "alter table public.rce_issues owner to docuaction_app")
    before = _state_of_world(su)
    assert "is not what PREPARE left" in _abort(fixture_db, ok=False)
    assert _state_of_world(su) == before
    _sql(su, "alter table public.rce_issues owner to docuaction_owner")
    assert "ABORT COMPLETE" in _abort(fixture_db)


def test_a_table_already_moved_without_a_ledger_is_left_alone(fixture_db, old_tree):
    su = _build(fixture_db, old_tree)
    _apply_sod_runbook_as_simulated_dba(fixture_db)
    _sql(su, "alter table public.rce_issues owner to docuaction_owner")
    before = _state_of_world(su)
    out = _run(_url_as(fixture_db, ENTRA_ADMIN), "--managed-prepare", "--i-understand-prepare-writes",
               "--restore-point", _now(), "--bootstrap-as-role", LEGACY_OWNER, ok=False)
    assert "no active PREPARE record" in out, out[-800:]
    assert "ownership is not guessed" in _abort(fixture_db, ok=False)
    assert _state_of_world(su) == before


def _start_blocked_prepare(fixture_db, su, restore_point):
    """A PREPARE in its own process, held mid-transaction by a reader of one table it must re-own."""
    from sqlalchemy import text
    holder = _eng(fixture_db).connect()
    holder.execute(text("select count(*) from public.report_export_jobs"))     # ACCESS SHARE until closed
    env = dict(os.environ, DATABASE_URL=_url_as(fixture_db, ENTRA_ADMIN), SECRET_KEY="t" * 64, ALLOWED_HOSTS="*")
    first = subprocess.Popen([sys.executable, PROFILE, "--managed-prepare", "--i-understand-prepare-writes",
                              "--restore-point", restore_point, "--bootstrap-as-role", LEGACY_OWNER,
                              "--target-revision", HEAD],
                             cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for _ in range(200):
        time.sleep(0.2)
        pid = _sql(su, "select max(pid) from pg_stat_activity where datname = current_database() "
                       "and wait_event_type = 'Lock' and query ilike 'ALTER TABLE%'")[0][0]
        if pid:
            return first, holder, pid
        assert first.poll() is None, first.stdout.read()[-1500:]
    raise AssertionError("PREPARE never reached the blocked statement")


def test_two_sessions_cannot_prepare_at_once(fixture_db, old_tree):
    su = _build(fixture_db, old_tree)
    _apply_sod_runbook_as_simulated_dba(fixture_db)
    _map_migration_identity(su)
    stated = _now()
    first, holder, _pid = _start_blocked_prepare(fixture_db, su, stated)
    try:
        later = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1))
        out = _run(_url_as(fixture_db, ENTRA_ADMIN), "--managed-prepare", "--i-understand-prepare-writes",
                   "--restore-point", later.strftime("%Y-%m-%dT%H:%M:%SZ"), "--bootstrap-as-role", LEGACY_OWNER, ok=False)
        assert "holds the lock" in out, out[-800:]
    finally:
        holder.close()
        holder.engine.dispose()
    assert first.wait(timeout=90) == 0, first.stdout.read()[-1500:]
    record = _record(su)
    assert record["restore_point"] == stated and record["state"] == "PREPARED", record


def test_interrupted_prepare_changes_nothing(fixture_db, old_tree):
    su = _build(fixture_db, old_tree)
    _apply_sod_runbook_as_simulated_dba(fixture_db)
    before = _state_of_world(su)
    first, holder, pid = _start_blocked_prepare(fixture_db, su, _now())
    try:
        assert _sql(su, "select pg_terminate_backend(:p)", p=pid)[0][0]
        assert first.wait(timeout=90) != 0
    finally:
        holder.close()
        holder.engine.dispose()
    assert _state_of_world(su) == before


def test_finalize_refuses_missing_or_excess_application_rights(fixture_db, old_tree):
    su = _ready(fixture_db, old_tree)
    assert "MANAGED MIGRATE COMPLETE" in _migrate(fixture_db)
    assert _record(su)["state"] == "MIGRATED"
    for broken, repair, needle in (
            ("revoke insert on rce_delivery_jobs from docuaction_app",
             "grant insert on rce_delivery_jobs to docuaction_app", "lacks INSERT on rce_delivery_jobs"),
            ("revoke update (promotion_status) on rce_source_records from docuaction_app",
             "grant update (promotion_status) on rce_source_records to docuaction_app",
             "column updates on rce_source_records"),
            ("grant update on rce_disposition_events to docuaction_app",
             "revoke update on rce_disposition_events from docuaction_app",
             "holds UPDATE on protected table rce_disposition_events"),
            ("alter table usps_call_quota rename column updated_at to updated_at_x; "
             "drop index public.ix_iqvia_hcp_snapshot_npi",
             "alter table usps_call_quota rename column updated_at_x to updated_at; "
             "create index ix_iqvia_hcp_snapshot_npi on public.iqvia_hcp_observation (npi)", "indexes missing")):
        _sql(su, broken)
        with su.connect() as c:
            owners = _tables(c)
        out = _finalize(fixture_db, ok=False)
        assert needle in out, (needle, out[-900:])
        with su.connect() as c:
            assert _tables(c) == owners, "a refused FINALIZE moves nothing"
        assert _record(su)["state"] == "VERIFICATION_FAILED"
        assert "ABORT only while" in _abort(fixture_db, ok=False)
        _sql(su, repair)
    assert "FINALIZE COMPLETE" in _finalize(fixture_db)
    assert _record(su)["state"] == "FINALIZED"


def test_gate_refuses_extra_rights_before_anything_runs(fixture_db, old_tree):
    su = _build(fixture_db, old_tree)
    _apply_sod_runbook_as_simulated_dba(fixture_db)
    _sql(su, "grant delete on rce_source_records to docuaction_app")
    before = _state_of_world(su)
    out = _run(_url_as(fixture_db, ENTRA_ADMIN), "--managed-prepare", "--i-understand-prepare-writes",
               "--restore-point", _now(), "--bootstrap-as-role", LEGACY_OWNER, ok=False)
    assert "differ from the recorded model" in out, out[-800:]
    assert _state_of_world(su) == before


def test_the_chain_does_not_start_unless_migrating_is_recorded(fixture_db, old_tree):
    from sqlalchemy import text
    su = _ready(fixture_db, old_tree)
    with su.begin() as c:           # every COMMENT now fails, so the ledger cannot be written
        c.execute(text("create schema test_only"))
        c.execute(text("create function test_only.block() returns event_trigger language plpgsql as "
                       "$$ begin raise exception 'blocked for test'; end $$"))
        c.execute(text("create event trigger test_only_block on ddl_command_start when tag in ('COMMENT') "
                       "execute function test_only.block()"))
    before = _state_of_world(su)
    out = _migrate(fixture_db, ok=False)
    assert "could not record state MIGRATING" in out, out[-800:]
    assert "Running upgrade" not in out and _state_of_world(su) == before


def test_finalize_refuses_replica_only_guards_and_column_insert_grants(fixture_db, old_tree):
    from sqlalchemy import text
    su = _ready(fixture_db, old_tree)
    _migrate(fixture_db)
    with su.begin() as c:
        table = c.execute(text("select tgrelid::regclass::text from pg_trigger "
                               "where tgname = 'trg_source_snapshot_guard'")).scalar()
    for damage, repair, needle in (
            (f"alter table {table} enable replica trigger trg_source_snapshot_guard",
             f"alter table {table} enable trigger trg_source_snapshot_guard", "enabled triggers missing"),
            ("grant insert (version_num) on alembic_version to docuaction_app",
             "revoke insert (version_num) on alembic_version from docuaction_app", "beyond the expected set")):
        with su.begin() as c:
            c.execute(text(damage))
        out = _finalize(fixture_db, ok=False)
        assert needle in out, out[-900:]
        with su.begin() as c:
            c.execute(text(repair))
    _finalize(fixture_db)


def _forge(su, **changes):
    """A rewritten record with a matching digest, which anyone able to write the comment can produce."""
    record = dict(_record(su), **changes)
    body = {k: v for k, v in record.items() if k != "digest"}
    record["digest"] = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    _set_comment(su, json.dumps(record, sort_keys=True))


def test_abort_is_blocked_while_the_chain_writes_even_if_the_step_lock_is_lost(fixture_db, old_tree):
    from sqlalchemy import text
    su = _ready(fixture_db, old_tree)
    holder = _eng(fixture_db).connect()
    holder.execute(text("select version_num from alembic_version for update"))   # stops the first version update
    env = dict(os.environ, DATABASE_URL=_url_as(fixture_db, MIGRATION_ID), SECRET_KEY="t" * 64, ALLOWED_HOSTS="*",
               CONV_ADMIN_ROLE=LEGACY_OWNER, DB_MIGRATION_LOCK_TIMEOUT="5min")
    migration = subprocess.Popen([sys.executable, PROFILE, "--managed-migrate", "--i-understand-migration-writes",
                                  "--target-revision", HEAD],
                                 cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        for _ in range(600):
            time.sleep(0.2)
            if _sql(su, "select count(*) from pg_stat_activity where datname = current_database() "
                        "and wait_event_type = 'Lock' and query ilike 'UPDATE alembic_version%'")[0][0]:
                break
            assert migration.poll() is None, migration.stdout.read()[-2000:]
        else:
            raise AssertionError("the chain never reached its first version update")
        killed = _sql(su, "select pg_terminate_backend(a.pid) from pg_stat_activity a join pg_locks l on l.pid = a.pid "
                          "where l.locktype = 'advisory' and a.datname = current_database() and a.state = 'idle' "
                          "and a.query ilike '%pg_try_advisory_lock%'")
        assert [tuple(r) for r in killed] == [(True,)], killed
        before = _state_of_world(su)
        for out in (_abort(fixture_db, ok=False), _finalize(fixture_db, ok=False)):
            assert "still writing to this database" in out, out[-800:]
        assert _state_of_world(su) == before
    finally:
        holder.rollback()
        holder.close()
        output = migration.communicate(timeout=300)[0]
    assert migration.returncode != 0 and "lock session was lost" in output, output[-2000:]
    _finalize(fixture_db)


def test_a_forged_record_cannot_make_abort_leave_the_window_open(fixture_db, old_tree):
    su = _build(fixture_db, old_tree)
    _apply_sod_runbook_as_simulated_dba(fixture_db)
    _map_migration_identity(su)
    grants_before = _grants_to_owner_role(su)
    _prepare(fixture_db)
    genuine = _record(su)
    _forge(su, added=[], ownership=[dict(e, changed=False) for e in genuine["ownership"]])
    assert "not an intact PREPARE" in _abort(fixture_db, ok=False)
    _forge(su, **dict(genuine, added=[]))
    out = _abort(fixture_db)
    assert "Still held by docuaction_owner" in out, out[-900:]
    owners = dict(_sql(su, "select relname, relowner::regrole::text from pg_class where relkind = 'r' "
                           "and relnamespace = 'public'::regnamespace"))
    assert {owners[t] for t in CHAIN_ALTERS} == {"docuaction_app"}
    # what the model never has outside the window is gone; only a grant it may have had beforehand can stay
    assert {row[0] for row in set(_grants_to_owner_role(su)) - set(grants_before)} <= {"audit_logs", "schema"}


def test_prepare_repeat_refuses_an_expired_restore_point(fixture_db, old_tree):
    su = _ready(fixture_db, old_tree)
    _forge(su, restore_point="2026-01-01T00:00:00Z")
    before = _state_of_world(su)
    out = _run(_url_as(fixture_db, ENTRA_ADMIN), "--managed-prepare", "--i-understand-prepare-writes",
               "--restore-point", _now(), "--bootstrap-as-role", LEGACY_OWNER, ok=False)
    assert "older than 24 hours" in out, out[-800:]
    assert _state_of_world(su) == before


def test_rights_reached_through_another_role_are_refused(fixture_db, old_tree):
    su = _ready(fixture_db, old_tree)
    _migrate(fixture_db)
    helper = "rehearsal_helper_" + uuid.uuid4().hex[:8]
    _sql(su, f"create role {helper} nologin")
    try:
        _sql(su, f"grant insert (version_num) on alembic_version to {helper}")
        _sql(su, f"grant {helper} to docuaction_app")
        out = _finalize(fixture_db, ok=False)
        assert "is a member of" in out and helper in out, out[-900:]
    finally:
        _sql(su, f"revoke {helper} from docuaction_app")
        _sql(su, f"revoke insert (version_num) on alembic_version from {helper}")
        _sql(su, f"drop role {helper}")
    _finalize(fixture_db)


def test_a_guard_trigger_on_another_table_does_not_count(fixture_db, old_tree):
    su = _ready(fixture_db, old_tree)
    _migrate(fixture_db)
    definition = _sql(su, "select pg_get_triggerdef(oid) from pg_trigger where tgname = 'trg_review_event_sod'")[0][0]
    _sql(su, "drop trigger trg_review_event_sod on review_decision_events")
    _sql(su, "create table public.test_decoy (id int)")
    _sql(su, "alter table public.test_decoy owner to docuaction_app")
    _sql(su, "create function public.test_noop() returns trigger language plpgsql as $$ begin return new; end $$")
    _sql(su, "create trigger trg_review_event_sod before insert on public.test_decoy "
             "for each row execute function public.test_noop()")
    out = _finalize(fixture_db, ok=False)
    assert "trg_review_event_sod on review_decision_events" in out, out[-900:]
    _sql(su, "drop table public.test_decoy")
    _sql(su, "drop function public.test_noop()")
    _sql(su, definition)
    _finalize(fixture_db)


def test_a_later_revision_in_the_repository_is_never_run(fixture_db, old_tree):
    su = _build(fixture_db, old_tree)
    _apply_sod_runbook_as_simulated_dba(fixture_db)
    _map_migration_identity(su)
    _prepare(fixture_db)
    later = os.path.join(REPO, "alembic", "versions", "zz_test_later_revision.py")
    with open(later, "w", encoding="utf-8") as revision:
        revision.write('from alembic import op\n'
                       f'revision = "zz_test_later"\ndown_revision = "{HEAD}"\n'
                       'branch_labels = depends_on = None\n\n\n'
                       'def upgrade():\n    op.execute("create table public.test_must_not_exist (id int)")\n\n\n'
                       'def downgrade():\n    pass\n')
    try:
        before = _state_of_world(su)
        for out in (_migrate(fixture_db, ok=False), _finalize(fixture_db, ok=False)):
            assert "runs only to 20261205_usps_call_quota" in out, out[-900:]
        assert _state_of_world(su) == before
    finally:
        os.remove(later)
    _migrate(fixture_db)
    _finalize(fixture_db)


def test_resume_needs_a_usable_restore_point(fixture_db, old_tree):
    su = _ready(fixture_db, old_tree)
    _plant_index(fixture_db, "ix_iqvia_assess_snapshot")
    _migrate(fixture_db, ok=False)
    _sql(su, "drop index public.ix_iqvia_assess_snapshot")
    _forge(su, restore_point="2026-01-01T00:00:00Z")
    stopped = "20261008_record_check_results"
    before = _state_of_world(su)
    assert "older than 24 hours" in _resume(fixture_db, stopped, ok=False)
    assert _state_of_world(su) == before
    fresh = _now()
    _run(_url_as(fixture_db, MIGRATION_ID), "--managed-resume", "--i-understand-migration-writes",
         "--expected-current", stopped, "--restore-point", fresh)
    record = _record(su)
    assert record["restore_point"] == "2026-01-01T00:00:00Z" and record["resume_restore_point"] == fresh, record


def test_a_late_state_write_cannot_overwrite_a_finalized_record(fixture_db, old_tree):
    su = _ready(fixture_db, old_tree)
    _migrate(fixture_db)
    _finalize(fixture_db)
    done = _record(su)
    late = ("import sys, sqlalchemy as sa\n"
            "sys.path.insert(0, 'scripts')\n"
            "import prod_managed_profile_20260903 as p\n"
            "engine = sa.create_engine(sys.argv[1])\n"
            "p._set_state(engine, 'MIGRATED', sys.argv[2], ('MIGRATING',))\n"
            "p._set_state(engine, 'MIGRATED', 'another-operation', ('FINALIZED',))\n")
    env = dict(os.environ, DATABASE_URL=fixture_db, SECRET_KEY="t" * 64, ALLOWED_HOSTS="*")
    out = subprocess.run([sys.executable, "-c", late, fixture_db, done["operation_id"]], cwd=REPO, env=env,
                         capture_output=True, text=True, check=True).stdout
    assert out.count("could not record state MIGRATED") == 2, out
    assert _record(su) == done


def test_owner_role_rights_reached_through_another_role_are_seen(fixture_db, old_tree):
    su = _build(fixture_db, old_tree)
    _apply_sod_runbook_as_simulated_dba(fixture_db)
    _map_migration_identity(su)
    helper = "rehearsal_helper_" + uuid.uuid4().hex[:8]
    _sql(su, f"create role {helper} nologin")
    try:
        _sql(su, f"grant insert on tefca_reg_audit_log to {helper}")
        _sql(su, f"grant {helper} to docuaction_owner")
        out = _run(_url_as(fixture_db, ENTRA_ADMIN), "--managed-prepare", "--i-understand-prepare-writes",
                   "--restore-point", _now(), "--bootstrap-as-role", LEGACY_OWNER, ok=False)
        assert "already holds ['insert:tefca_reg_audit_log']" in out, out[-900:]
        _sql(su, f"revoke {helper} from docuaction_owner")
        _prepare(fixture_db)
        _sql(su, f"grant {helper} to docuaction_owner")
        out = _abort(fixture_db, ok=False)
        assert "ABORT could not restore ['insert:tefca_reg_audit_log']" in out, out[-900:]
    finally:
        _sql(su, f"revoke {helper} from docuaction_owner")
        _sql(su, f"revoke insert on tefca_reg_audit_log from {helper}")
        _sql(su, f"drop role {helper}")
    _abort(fixture_db)


def test_prepare_refuses_when_an_owned_sequence_would_become_unusable(fixture_db, old_tree):
    su = _build(fixture_db, old_tree)
    _apply_sod_runbook_as_simulated_dba(fixture_db)
    _map_migration_identity(su)
    _sql(su, "create sequence public.test_owned_seq")
    _sql(su, "alter sequence public.test_owned_seq owner to docuaction_app")
    _sql(su, "alter sequence public.test_owned_seq owned by public.rce_issues.id")
    before = _state_of_world(su)
    out = _run(_url_as(fixture_db, ENTRA_ADMIN), "--managed-prepare", "--i-understand-prepare-writes",
               "--restore-point", _now(), "--bootstrap-as-role", LEGACY_OWNER, ok=False)
    assert "could not use sequence(s) ['test_owned_seq']" in out, out[-900:]
    assert _state_of_world(su) == before
    _sql(su, "drop sequence public.test_owned_seq")
    _prepare(fixture_db)


def test_a_guard_trigger_with_fewer_events_does_not_count(fixture_db, old_tree):
    su = _ready(fixture_db, old_tree)
    _migrate(fixture_db)
    name = "trg_review_event_append_only_rows"
    definition = _sql(su, f"select pg_get_triggerdef(oid) from pg_trigger where tgname = '{name}'")[0][0]
    _sql(su, f"drop trigger {name} on review_decision_events")
    _sql(su, f"create trigger {name} before update on review_decision_events for each row "
             "execute function review_event_append_only_guard()")
    out = _finalize(fixture_db, ok=False)
    assert f"{name} on review_decision_events runs review_event_append_only_guard type 27" in out, out[-900:]
    _sql(su, f"drop trigger {name} on review_decision_events")
    _sql(su, definition)
    _finalize(fixture_db)


def test_the_application_must_be_able_to_take_ownership_back(fixture_db, old_tree):
    su = _build(fixture_db, old_tree)
    _apply_sod_runbook_as_simulated_dba(fixture_db)
    _map_migration_identity(su)
    revoke, grant = ("revoke create on schema public from docuaction_app",
                     "grant create on schema public to docuaction_app")
    _sql(su, revoke)
    before = _state_of_world(su)
    out = _run(_url_as(fixture_db, ENTRA_ADMIN), "--managed-prepare", "--i-understand-prepare-writes",
               "--restore-point", _now(), "--bootstrap-as-role", LEGACY_OWNER, ok=False)
    assert "lacks CREATE on schema public" in out, out[-900:]
    assert _state_of_world(su) == before
    _sql(su, grant)
    _prepare(fixture_db)
    _sql(su, revoke)
    before = _state_of_world(su)
    out = _migrate(fixture_db, ok=False)
    assert "lacks CREATE on schema public" in out, out[-900:]
    assert _state_of_world(su) == before
    _sql(su, grant)
    _abort(fixture_db)


def test_the_writing_connection_rechecks_the_expected_revision(fixture_db, old_tree):
    su = _ready(fixture_db, old_tree)
    _forge(su, state="MIGRATING")
    env = dict(os.environ, DATABASE_URL=_url_as(fixture_db, MIGRATION_ID), SECRET_KEY="t" * 64, ALLOWED_HOSTS="*",
               DB_MIGRATION_ROLE="docuaction_owner", DB_APP_ROLE="docuaction_app",
               DB_MIGRATION_ADVISORY_KEY="docuaction.managed_chain",
               DB_MIGRATION_OPERATION_ID=_record(su)["operation_id"],
               DB_MIGRATION_EXPECTED_CURRENT="20261008_record_check_results")   # what a stale RESUME expects
    before = _state_of_world(su)
    done = subprocess.run([sys.executable, "-m", "alembic", "upgrade", HEAD], cwd=REPO, env=env,
                          capture_output=True, text=True)
    assert done.returncode != 0 and "not the expected '20261008_record_check_results'" in done.stderr, done.stderr[-1500:]
    assert _state_of_world(su) == before


def test_a_weakened_trigger_condition_does_not_count(fixture_db, old_tree):
    su = _ready(fixture_db, old_tree)
    _migrate(fixture_db)
    name = "trg_area1_record_mutation"
    definition = _sql(su, f"select pg_get_triggerdef(oid) from pg_trigger where tgname = '{name}'")[0][0]
    _sql(su, f"drop trigger {name} on rce_source_records")
    _sql(su, f"create trigger {name} before update on rce_source_records for each row when (false) "
             "execute function area1_log_mutation()")
    out = _finalize(fixture_db, ok=False)
    assert "does not have its expected WHEN condition" in out, out[-900:]
    _sql(su, f"drop trigger {name} on rce_source_records")
    _sql(su, definition)
    _finalize(fixture_db)


def _refused_prepare(fixture_db, su):
    before = _state_of_world(su)
    out = _run(_url_as(fixture_db, ENTRA_ADMIN), "--managed-prepare", "--i-understand-prepare-writes",
               "--restore-point", _now(), "--bootstrap-as-role", LEGACY_OWNER, ok=False)
    assert _state_of_world(su) == before
    return out


def _owner_holds(su, table, privilege):
    return _sql(su, "select count(*) from pg_class c cross join lateral aclexplode(c.relacl) a "
                    "where c.oid = to_regclass(:t) and a.grantee = to_regrole('docuaction_owner') "
                    "and a.privilege_type = :p", t=f"public.{table}", p=privilege)[0][0]


def test_prepare_refuses_grants_an_ownership_round_trip_would_not_keep(fixture_db, old_tree):
    su = _build(fixture_db, old_tree)
    _apply_sod_runbook_as_simulated_dba(fixture_db)
    # why: the server itself drops a standing grant when a table goes to the grantee and comes back
    _sql(su, "create table public.test_round_trip (id int)")
    _sql(su, "alter table public.test_round_trip owner to docuaction_app")
    _sql(su, "grant references on public.test_round_trip to docuaction_owner")
    assert _owner_holds(su, "test_round_trip", "REFERENCES") == 1
    _sql(su, "alter table public.test_round_trip owner to docuaction_owner")
    _sql(su, "grant select, insert, update, delete on public.test_round_trip to docuaction_app")
    _sql(su, "alter table public.test_round_trip owner to docuaction_app")
    assert _owner_holds(su, "test_round_trip", "REFERENCES") == 0
    _sql(su, "drop table public.test_round_trip")
    for grant, revoke, needle in (
            ("grant references on review_records to docuaction_owner",
             "revoke references on review_records from docuaction_owner", "REFERENCES on review_records"),
            ("grant update (assigned_at) on review_records to docuaction_owner",
             "revoke update (assigned_at) on review_records from docuaction_owner",
             "UPDATE on review_records.assigned_at"),
            ("revoke truncate on rce_issues from docuaction_app",
             "grant truncate on rce_issues to docuaction_app", "revoked ['TRUNCATE'] from itself on rce_issues")):
        _sql(su, grant)
        out = _refused_prepare(fixture_db, su)
        assert needle in out, (needle, out[-900:])
        _sql(su, revoke)
    _prepare(fixture_db)
    _abort(fixture_db)


def test_row_level_security_is_refused_before_and_after(fixture_db, old_tree):
    su = _build(fixture_db, old_tree)
    _apply_sod_runbook_as_simulated_dba(fixture_db)
    _map_migration_identity(su)
    _sql(su, "alter table public.review_records enable row level security")
    out = _refused_prepare(fixture_db, su)
    assert "row-level security is enabled on ['review_records']" in out, out[-900:]
    _sql(su, "alter table public.review_records disable row level security")
    _prepare(fixture_db)
    _migrate(fixture_db)
    _sql(su, "alter table public.rce_delivery_jobs enable row level security")
    out = _finalize(fixture_db, ok=False)
    assert "row-level security is enabled on ['rce_delivery_jobs']" in out, out[-900:]
    _sql(su, "alter table public.rce_delivery_jobs disable row level security")
    _finalize(fixture_db)


def test_write_grants_to_other_logins_on_protected_tables_are_refused(fixture_db, old_tree):
    su = _build(fixture_db, old_tree)
    _apply_sod_runbook_as_simulated_dba(fixture_db)
    _map_migration_identity(su)
    other = "rehearsal_other_" + uuid.uuid4().hex[:8]
    _sql(su, f"create role {other} login")
    try:
        _sql(su, f"grant delete on rce_source_records to {other}")
        out = _refused_prepare(fixture_db, su)
        assert f"{other}: DELETE on rce_source_records" in out, out[-900:]
        _sql(su, f"revoke delete on rce_source_records from {other}")
        _sql(su, f"grant select on rce_source_records to {other}")      # reading is not refused
        _prepare(fixture_db)
        _migrate(fixture_db)
        for grant, revoke, needle in (
                (f"grant delete on review_decision_events to {other}",
                 f"revoke delete on review_decision_events from {other}", f"{other}: DELETE on review_decision_events"),
                ("grant update (version_num) on alembic_version to public",
                 "revoke update (version_num) on alembic_version from public",
                 "PUBLIC: UPDATE on alembic_version.version_num")):
            _sql(su, grant)
            out = _finalize(fixture_db, ok=False)
            assert needle in out, (needle, out[-900:])
            _sql(su, revoke)
        _finalize(fixture_db)
    finally:
        _sql(su, f"drop owned by {other}")
        _sql(su, f"drop role {other}")


def test_the_chain_refuses_a_revision_table_that_is_not_the_public_one(fixture_db, old_tree):
    su = _ready(fixture_db, old_tree)
    # the migration role's search_path is "$user", public: a schema of its own name shadows public
    _sql(su, "create schema docuaction_owner authorization docuaction_owner")
    _sql(su, "create table docuaction_owner.alembic_version (version_num varchar(32) primary key)")
    _sql(su, "alter table docuaction_owner.alembic_version owner to docuaction_owner")
    _sql(su, "insert into docuaction_owner.alembic_version values (:v)", v=START)
    out = _migrate(fixture_db, ok=False)
    assert "do not resolve to schema public" in out and "Running upgrade" not in out, out[-1500:]
    with su.connect() as c:
        assert _version(c) == [START]
    _sql(su, "drop schema docuaction_owner cascade")
    _migrate(fixture_db)
    _finalize(fixture_db)


def test_the_target_is_stated_and_held_for_the_whole_run(fixture_db, old_tree):
    su = _build(fixture_db, old_tree)
    _apply_sod_runbook_as_simulated_dba(fixture_db)
    _map_migration_identity(su)
    other = next(t for t in ("20261205_usps_call_quota", "20261207_intake_snapshot_writer") if t != HEAD)
    before = _state_of_world(su)
    for value, needle in (("none", "never inferred"), (other, "not the head of this checkout")):
        out = _run(_url_as(fixture_db, ENTRA_ADMIN), "--managed-prepare", "--i-understand-prepare-writes",
                   "--restore-point", _now(), "--bootstrap-as-role", LEGACY_OWNER, "--target-revision", value, ok=False)
        assert needle in out, out[-800:]
    assert _state_of_world(su) == before
    _prepare(fixture_db)
    assert _record(su)["target"] == HEAD
    _forge(su, target=other)            # as left by a PREPARE from another release
    before = _state_of_world(su)
    assert "was prepared for target" in _migrate(fixture_db, ok=False)
    assert _state_of_world(su) == before
    _forge(su, target=HEAD)
    _migrate(fixture_db)
    _forge(su, target=other)
    before = _state_of_world(su)
    assert "was prepared for target" in _finalize(fixture_db, ok=False)
    assert _state_of_world(su) == before
    _forge(su, target=HEAD)
    _finalize(fixture_db)


# ---- 2026-12-13: absent SoD function; non-inheriting migration membership ---------------------------------

def test_absent_sod_function_is_not_a_dead_end(fixture_db, old_tree):
    """The runbook tolerates a missing review_event_enforce_sod(); the gate must too, because revision
    20261012 creates it as the owner role. Before this the runbook passed and PREPARE then refused for ever."""
    su = _build(fixture_db, old_tree)
    _sql(su, "drop trigger if exists trg_review_event_sod on review_decision_events")
    _sql(su, "drop function public.review_event_enforce_sod()")
    _apply_sod_runbook_as_simulated_dba(fixture_db)
    _map_migration_identity(su)
    assert "NOTE: function review_event_enforce_sod does not exist" in _prepare(fixture_db)
    assert "MANAGED MIGRATE COMPLETE" in _migrate(fixture_db)
    assert "FINALIZE COMPLETE" in _finalize(fixture_db)
    assert _sql(su, "select proowner::regrole::text from pg_proc where proname = 'review_event_enforce_sod'") \
        == [("docuaction_owner",)]
    assert _sql(su, "select count(*) from pg_trigger where tgname = 'trg_review_event_sod' "
                    "and tgenabled in ('O', 'A')") == [(1,)]


def test_sod_function_owned_by_another_role_is_still_refused(fixture_db, old_tree):
    su = _build(fixture_db, old_tree)
    _apply_sod_runbook_as_simulated_dba(fixture_db)
    _sql(su, "alter function public.review_event_enforce_sod() owner to docuaction_app")
    refused = _run(_url_as(fixture_db, ENTRA_ADMIN), "--managed-prepare", "--i-understand-prepare-writes",
                   "--restore-point", _now(), "--bootstrap-as-role", LEGACY_OWNER, ok=False)
    assert "function review_event_enforce_sod owner(s) ['docuaction_app']" in refused


def test_non_inheriting_migration_membership_is_refused_in_words(fixture_db, old_tree):
    su = _ready(fixture_db, old_tree)
    with su.connect() as c:
        c.execution_options(isolation_level="AUTOCOMMIT").exec_driver_sql(
            f"GRANT docuaction_owner TO {MIGRATION_ID} WITH INHERIT FALSE, SET TRUE")
    try:
        refused = _migrate(fixture_db, ok=False)
        assert "the membership does not inherit" in refused and "Traceback" not in refused, refused
        with su.connect() as c:
            assert _version(c) == [START]
    finally:
        with su.connect() as c:
            c.execution_options(isolation_level="AUTOCOMMIT").exec_driver_sql(
                f"GRANT docuaction_owner TO {MIGRATION_ID} WITH INHERIT TRUE, SET TRUE")
    assert "MANAGED MIGRATE COMPLETE" in _migrate(fixture_db)
