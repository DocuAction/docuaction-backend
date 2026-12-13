"""Full rehearsal of the 20260903 managed profile on synthetic data (CI only; not a pytest module).

    start schema built from history -> previous application run -> PREPARE / ABORT -> PREPARE ->
    previous application restarted inside the window -> migration killed during a concurrent index
    build -> resume -> FINALIZE -> previous application on the new schema -> restore drill.

Needs CONV_SUPERUSER_URL (disposable PostgreSQL), OLD_APP_PYTHON (an environment with the previous
commit's requirements) and PG_CONTAINER, the server container, so pg_dump / pg_restore are the server's own version.
"""
import collections
import datetime
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rehearsal_isolation as isolation  # noqa: E402
import test_prod_managed_20260903_integration as base  # noqa: E402
from sqlalchemy import text  # noqa: E402

SU = os.environ["CONV_SUPERUSER_URL"]
isolation.require_loopback_url(SU)          # before anything is dropped or created with it
os.environ.setdefault("DATABASE_URL", SU)   # current-code imports require one; each step passes its own
OLD_PYTHON = os.environ["OLD_APP_PYTHON"]
IN_SERVER = ["docker", "exec", os.environ["PG_CONTAINER"]]
DB, DRILL = "rehearsal_20260903", "rehearsal_restore"
URL = SU.rsplit("/", 1)[0] + "/" + DB
DRILL_URL = SU.rsplit("/", 1)[0] + "/" + DRILL
PORT = 8765
EMAIL, PASSWORD = "rehearsal.user@synthetic-agency.gov", "Rehearsal-Passw0rd!2026"
MUST_SEED = ["users", "audit_logs", "review_records", "tefca_reg_audit_log", "tefca_reg_entities",
             "rce_source_intakes", "rce_source_records", "rce_curated_records", "rce_issues",
             "report_export_jobs"] + base.BULLETIN
findings = []
lazy_creators = {}      # {request path: tables the previous application created while serving it}
declared_skips = {}     # {run label: requests that run left out because their route group creates tables}
GUARD_DIR = os.path.join(tempfile.gettempdir(), "rehearsal-guard")


def step(message):
    print(f"\n=== {datetime.datetime.now(datetime.timezone.utc):%H:%M:%S} {message}", flush=True)


def admin(statement):
    with base._eng(SU).connect() as c:
        c.execution_options(isolation_level="AUTOCOMMIT").execute(text(statement))


def export(commit_paths, target):
    r = subprocess.run(["git", "archive", "--format=tar", base.OLD_COMMIT, *commit_paths], cwd=base.REPO,
                       capture_output=True, check=True)
    with tarfile.open(fileobj=io.BytesIO(r.stdout)) as tar:
        tar.extractall(target, filter="data")


# ---------------------------------------------------------------- synthetic rows
def _value(udt, length, labels, n):
    if labels:
        return labels[0]
    if udt in ("varchar", "text", "bpchar"):
        value = uuid.uuid4().hex[:12] + f"-{n}"
        return value[:length] if length else value
    return {"uuid": str(uuid.uuid4()), "int2": n, "int4": n, "int8": n, "float4": n, "float8": n, "numeric": n,
            "bool": True, "json": "{}", "jsonb": "{}", "bytea": b"x", "date": datetime.date(2026, 1, 1),
            "timestamp": datetime.datetime(2026, 1, 1, 12), "inet": "127.0.0.1",
            "timestamptz": datetime.datetime(2026, 1, 1, 12, tzinfo=datetime.timezone.utc)}.get(
                udt, "{}" if udt.startswith("_") else "s")


def seed_every_table(engine):
    """Two rows in every existing table, foreign keys and triggers off (superuser, synthetic data)."""
    seeded, skipped = set(), {}
    with engine.begin() as c:
        c.execute(text("set local session_replication_role = replica"))
        tables = [t for t in base._tables(c) if t != "alembic_version"]
        for table in sorted(tables):
            columns = c.execute(text(
                "select column_name, udt_name, character_maximum_length, is_nullable, column_default "
                "from information_schema.columns where table_schema='public' and table_name=:t "
                "and is_generated='NEVER' and is_identity='NO' order by ordinal_position"), {"t": table}).all()
            labels = {udt: c.execute(text(
                "select enumlabel from pg_enum e join pg_type y on y.oid=e.enumtypid where y.typname=:u "
                "order by enumsortorder"), {"u": udt}).scalars().all() for udt in {col[1] for col in columns}}
            checks = c.execute(text(
                "select conname, pg_get_constraintdef(oid) from pg_constraint where contype='c' "
                "and conrelid = to_regclass('public.' || :t)"), {"t": table}).all()
            allowed = {}
            for col in columns:
                for _name, definition in checks:
                    found = re.search(rf"\b{col[0]}\b[^']*?(?:= ANY \(\(?ARRAY\[|= |IN \()\(?'([^']*)'", definition)
                    if found:
                        allowed.setdefault(col[0], found.group(1))
                if "sha256" in col[0]:
                    allowed[col[0]] = "a" * 64
            minimal = [col for col in columns if col[3] == "NO" and col[4] is None]
            named = [col for col in columns if col in minimal or col[0] in allowed]
            for wanted in (columns, named, minimal):
                try:
                    with c.begin_nested():
                        for n in (1, 2):
                            names = ", ".join(f'"{col[0]}"' for col in wanted)
                            binds = ", ".join(f"cast(:p{i} as {col[1] if not col[1].startswith('_') else col[1][1:] + '[]'})"
                                              for i, col in enumerate(wanted))
                            c.execute(text(f'insert into public."{table}" ({names}) values ({binds})'),
                                      {f"p{i}": allowed.get(col[0], _value(col[1], col[2], labels[col[1]], n))
                                       for i, col in enumerate(wanted)})
                    seeded.add(table)
                    break
                except Exception as exc:  # noqa: BLE001 - reported below
                    skipped[table] = str(exc).splitlines()[0][-70:] + " " + " ;; ".join(
                        d for nm, d in checks if nm in str(exc).splitlines()[0])[:300]
    skipped = {t: why for t, why in skipped.items() if t not in seeded}
    print(f"seeded {len(seeded)} of {len(tables)} tables; not seeded: {skipped}")
    return seeded


# ---------------------------------------------------------------- snapshots
def row_hashes(engine, columns_by_table):
    out = {}
    with engine.connect() as c:
        for table, columns in columns_by_table.items():
            listed = ", ".join(f'"{x}"' for x in columns)
            out[table] = collections.Counter(c.execute(text(
                f'select md5(r::text) from (select {listed} from public."{table}") r')).scalars().all())
    return out


def privileges(engine):
    """Owners, effective ACL entries and memberships, independent of how the ACL is stored."""
    with engine.connect() as c:
        q = lambda sql: {tuple(r) for r in c.execute(text(sql))}  # noqa: E731
        who = "case when a.grantee = 0 then 'PUBLIC' else a.grantee::regrole::text end"
        return {
            "owners": q("select relname, relowner::regrole::text from pg_class "
                        "where relnamespace='public'::regnamespace and relkind in ('r','v','S')"),
            "grants": q(f"select c.relname, {who}, a.privilege_type, a.is_grantable from pg_class c cross join lateral "
                        "aclexplode(coalesce(c.relacl, acldefault(case when c.relkind='S' then 's' else 'r' end::\"char\", "
                        "c.relowner))) a where c.relnamespace='public'::regnamespace and c.relkind in ('r','v','S')"),
            "columns": q(f"select c.relname, t.attname, {who}, a.privilege_type from pg_attribute t join pg_class c "
                         "on c.oid=t.attrelid cross join lateral aclexplode(t.attacl) a "
                         "where c.relnamespace='public'::regnamespace"),
            "schema": q(f"select {who}, a.privilege_type from pg_namespace n cross join lateral "
                        "aclexplode(n.nspacl) a where n.nspname='public'"),
            "defaults": q("select defaclrole::regrole::text, defaclobjtype::text, defaclacl::text from pg_default_acl"),
            "memberships": q("select member::regrole::text, roleid::regrole::text, admin_option from pg_auth_members"),
            "functions": q("select proname, proowner::regrole::text, coalesce(proacl::text,'') from pg_proc "
                           "where pronamespace='public'::regnamespace"),
        }


def compare_privileges(before, after, label, objects=None):
    removed, added = {}, {}
    for key in before:
        old, new = before[key], after[key]
        if objects is not None and key in ("owners", "grants", "columns", "functions"):
            new = {r for r in new if r[0] in objects[key]}
        if old - new:
            removed[key] = sorted(old - new)
        if new - old:
            added[key] = sorted(new - old)
    print(f"{label}: removed={removed} added={added}")
    return removed, added


# ---------------------------------------------------------------- the previous application
def old_env(database_url, app_dir):
    return isolation.application_env(database_url, app_dir, GUARD_DIR, PORT)


def request(method, path, body=None, token=None):
    for _ in range(8):
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", method=method,
                                     data=None if body is None else json.dumps(body).encode())
        req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            if e.code != 429:
                return e.code, e.read()
            time.sleep(6)
        except (TimeoutError, OSError):
            return "timeout", b""
    return 429, b""


class ExclusiveLockSampler(threading.Thread):
    """First and last moment an ACCESS EXCLUSIVE lock is seen on a table the chain alters (20 ms sampling)."""

    def __init__(self, url):
        super().__init__(daemon=True)
        self.url, self.stop, self.first, self.last = url, threading.Event(), None, None

    def run(self):
        statement = text("select count(*) from pg_locks l join pg_class c on c.oid = l.relation "
                         "where l.mode = 'AccessExclusiveLock' and l.granted and c.relname = any(:t)")
        with base._eng(self.url).connect().execution_options(isolation_level="AUTOCOMMIT") as c:
            while not self.stop.is_set():
                if c.execute(statement, {"t": list(base.CHAIN_ALTERS)}).scalar():
                    now = time.monotonic()
                    self.first, self.last = self.first or now, now
                time.sleep(0.02)

    def seconds(self):
        return round(self.last - self.first, 2) if self.first else 0.0


def tables_of(superuser):
    with superuser.connect() as c:
        return set(base._tables(c))


def run_old_app(label, database_url, superuser, app_dir, signup=False, only=None, python=None):
    """Start the application as the application role; sign in, read, write. Returns (statuses, diagnostics)."""
    python = python or OLD_PYTHON
    app_url = base._url_as(database_url, "docuaction_app", pw=base.APP_PW)
    log_path = os.path.join(tempfile.gettempdir(), f"old-app-{label}.log")
    env = old_env(app_url, app_dir)
    paths = subprocess.run(
        [python, "-c", "import json\nfrom app.main import app\n"
         "s=app.openapi()\nprint('@@'+json.dumps(sorted(p for p,o in s['paths'].items() if 'get' in o and '{' not in p)))"],
        cwd=app_dir, env=env, capture_output=True, text=True, check=True).stdout.split("@@")[-1]
    results = {}
    with open(log_path, "w") as log:
        server = subprocess.Popen([python, "-m", "uvicorn", "app.main:app", "--port", str(PORT), "--loop", "asyncio"],
                                  cwd=app_dir, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            for _ in range(90):
                time.sleep(1)
                if server.poll() is not None or request("GET", "/health")[0] == 200:
                    break
            assert server.poll() is None and request("GET", "/health")[0] == 200, open(log_path).read()[-3000:]
            if signup:
                results["POST signup"] = request("POST", "/api/auth/signup", {
                    "email": EMAIL, "password": PASSWORD, "full_name": "Rehearsal User", "company": "Synthetic"})[0]
                with superuser.begin() as c:      # the administrator approval step
                    n = c.execute(text("update users set is_verified=true, is_active=true, status='active', "
                                       "role='admin', plan='enterprise' where email=:e"), {"e": EMAIL}).rowcount
                assert n == 1, ("signup did not create the user", results, open(log_path).read()[-3000:])
            status, body = request("POST", "/api/auth/login", {"email": EMAIL, "password": PASSWORD})
            results["POST login"] = status
            assert status == 200, (label, status, body[:300], open(log_path).read()[-3000:])
            token = json.loads(body)["access_token"]
            results["GET me"] = request("GET", "/api/auth/me", token=token)[0]
            probe = f"recipient.{label}@synthetic-agency.gov"
            results["POST bulletin recipient"] = request("POST", "/api/v1/bulletin/recipients", {
                "email": probe, "name": label}, token=token)[0]
            with superuser.begin() as c:      # the write must have landed; then it is removed
                rows = c.execute(text("delete from bulletin_recipients where email = :e"), {"e": probe}).rowcount
            isolation.require_write(results["POST bulletin recipient"], rows, label)
            skip = {"/".join(p.split("/")[:3]) for p in lazy_creators}
            existing = tables_of(superuser)
            declared_skips[label] = []
            for path in only or json.loads(paths):
                if not only and "/".join(path.split("/")[:3]) in skip:
                    declared_skips[label].append(f"GET {path}")
                    continue
                results[f"GET {path}"] = request("GET", path, token=token)[0]
                now = tables_of(superuser)
                if now - existing:
                    lazy_creators[path] = sorted(now - existing)
                    print(f"  NOTE: GET {path} made the previous application CREATE tables: {sorted(now - existing)}")
                    existing = now
            results["POST logout"] = request("POST", "/api/auth/logout", {}, token=token)[0]
        finally:
            server.terminate()
            server.wait(timeout=30)
    errors = isolation.diagnostics(open(log_path, errors="replace").read())
    blocked = isolation.check_egress(env["REHEARSAL_EGRESS_LOG"])
    tally = collections.Counter(str(v) for v in results.values())
    print(f"application [{label}]: {len(results)} requests, statuses {dict(tally)}")
    print(f"  sign-in={results['POST login']} me={results['GET me']} recipient write="
          f"{results['POST bulletin recipient']}; schema/permission diagnostics={dict(errors)}")
    print(f"  outbound destinations refused by the guard: {blocked}")
    if declared_skips.get(label):
        print(f"  NOT requested in this run (route groups that create tables): {declared_skips[label]}")
    return results, errors


def compare_runs(reference, run, label, run_label):
    (ref, ref_errors), (got, got_errors) = reference, run
    missing = isolation.missing_requests(ref, got, declared_skips.get(run_label, ()))
    if missing:
        findings.append(f"{label}: baseline requests this run did not make and did not declare: {missing}")
    differences = {k: (ref.get(k), got.get(k)) for k in set(ref) | set(got)
                   if k in got and ref.get(k) != got.get(k) and k != "POST signup"}
    print(f"  against baseline [{label}]: {len(differences)} status difference(s) {differences}")
    broken = {k: v for k, v in differences.items() if v[1] == "timeout" or (isinstance(v[1], int) and v[1] >= 400)}
    if broken:
        findings.append(f"{label}: previous application requests that now fail: {broken}")
    appeared = isolation.new_diagnostics(ref_errors, got_errors)
    if appeared:
        findings.append(f"{label}: new schema/permission diagnostics: {appeared}")


# ---------------------------------------------------------------- the rehearsal
def main():
    work = pathlib.Path(tempfile.mkdtemp())
    build_tree, app_dir = work / "build", work / "app"
    export(["app", "alembic", "alembic.ini"], build_tree)
    (build_tree / "jose").mkdir()
    (build_tree / "jose" / "__init__.py").write_text("JWTError = Exception\njwt = jwk = None\n", encoding="utf-8")
    export([], app_dir)
    for name in (DB, DRILL):
        admin(f'drop database if exists "{name}" with (force)')
    admin(f'create database "{DB}"')

    print(f"target revision of this checkout: {base.HEAD}")
    step("start schema at 20260903_delivery_grants, DBA step, synthetic rows in every table")
    su = base._build(URL, str(build_tree))
    base._apply_sod_runbook_as_simulated_dba(URL)
    base._map_migration_identity(su)
    seeded = seed_every_table(su)
    assert not set(MUST_SEED) - seeded, f"required tables not seeded: {sorted(set(MUST_SEED) - seeded)}"

    step("previous application on the start schema (baseline)")
    baseline = run_old_app("start", URL, su, str(app_dir), signup=True)

    created = sorted({t for tables in lazy_creators.values() for t in tables})
    if created:      # synthetic database: back to the recorded start state; those routes are not requested again
        with su.begin() as c:
            for table in created:
                c.execute(text(f'drop table if exists public."{table}" cascade'))
        print(f"removed {len(created)} lazily created tables")

    step("restore point: dump; privilege snapshot")
    columns = {t: c for t, c in base._columns_by_table(su).items() if t != "alembic_version"}
    at_restore_point = row_hashes(su, columns)
    before = privileges(su)
    dump = "/tmp/restore_point.dump"       # inside the server container
    subprocess.run([*IN_SERVER, "pg_dump", "-Fc", "-f", dump, URL], check=True)

    step("PREPARE then ABORT: privileges must be exactly as before")
    base._prepare(URL)
    base._abort(URL)
    removed, added = compare_privileges(before, privileges(su), "after ABORT")
    assert not removed and not added

    step("PREPARE; previous application restarted inside the window")
    base._prepare(URL)
    compare_runs(baseline, run_old_app("window", URL, su, str(app_dir)), "inside the window", "window")
    columns["review_records"] = [c for c in columns["review_records"]
                                 if c not in ("classification_rule", "classification_rule_version")]
    data_before = row_hashes(su, columns)

    step("migration connection killed during a concurrent index build")
    env = dict(os.environ, DATABASE_URL=base._url_as(URL, base.MIGRATION_ID), SECRET_KEY="t" * 64,
               ALLOWED_HOSTS="*", CONV_ADMIN_ROLE=base.LEGACY_OWNER, DB_MIGRATION_LOCK_TIMEOUT="10min")
    holder = base._eng(URL).connect().execution_options(isolation_level="REPEATABLE READ")
    holder.execute(text("select count(*) from users"))
    log = open(work / "interrupted.log", "w")
    sampler = ExclusiveLockSampler(URL)
    sampler.start()
    started = time.monotonic()
    migration = subprocess.Popen([sys.executable, base.PROFILE, "--managed-migrate",
                                  "--i-understand-migration-writes", "--target-revision", base.HEAD],
                                 cwd=base.REPO, env=env, stdout=log, stderr=log)
    killed = False
    for _ in range(600):
        time.sleep(0.5)
        if migration.poll() is not None:
            break
        with su.connect() as c:
            pid = c.execute(text("select pid from pg_stat_activity where datname = current_database() and "
                                 "query ilike 'CREATE INDEX CONCURRENTLY%' and pid <> pg_backend_pid()")).scalar()
            if pid:
                killed = c.execute(text("select pg_terminate_backend(:p)"), {"p": pid}).scalar()
                break
    migration.wait(timeout=120)
    holder.close()
    sampler.stop.set()
    sampler.join(timeout=10)
    print(f"DURATION migrate until interrupted: {time.monotonic() - started:.1f}s; "
          "exclusive locks on altered tables: "
          + ("none sampled" if sampler.first is None else f"{sampler.seconds()}s between first and last sample"))
    assert killed and migration.returncode != 0, (work / "interrupted.log").read_text()[-3000:]
    with su.connect() as c:
        stopped_at = base._version(c)
    print("killed; database is at", stopped_at)
    assert stopped_at == ["20261008_record_check_results"]

    step("resume, FINALIZE twice")
    started = time.monotonic()
    print(base._resume(URL, stopped_at[0])[-600:])
    print(f"DURATION resume to head: {time.monotonic() - started:.1f}s")
    started = time.monotonic()
    base._finalize(URL)
    print(f"DURATION finalize: {time.monotonic() - started:.1f}s")
    base._finalize(URL)
    with su.connect() as c:
        assert base._version(c) == [base.HEAD]

    step("pre-existing rows and values")
    data_after = row_hashes(su, columns)
    lost = {t: sum((data_before[t] - data_after[t]).values()) for t in columns if data_before[t] - data_after[t]}
    gained = {t: sum((data_after[t] - data_before[t]).values()) for t in columns if data_after[t] - data_before[t]}
    total = sum(sum(v.values()) for v in data_before.values())
    print(f"{len(columns)} tables, {total} rows hashed: changed or lost={lost} added={gained}")
    assert not lost and gained == {"tefca_reg_audit_log": 1}
    for category, prefixes in (("deliveries and RCE records", ("rce_",)), ("classification, reviews and holds",
                               ("review_",)), ("IQVIA advisory", ("iqvia_",)), ("audit and history",
                               ("audit_", "tefca_reg_audit", "area1_", "tefca_entity_versions")),
                               ("Bulletin", ("bulletin_",)), ("TEFCA", ("tefca_",))):
        names = [t for t in columns if t.startswith(prefixes)]
        print(f"  unchanged [{category}]: {len(names)} tables, {sum(sum(data_before[t].values()) for t in names)} rows")
    with su.connect() as c:
        marked = c.execute(text("select review_id from review_records where classification_rule='DEFAULT-UNMATCHED'")).all()
    assert [tuple(r) for r in marked] == [("REV-DEFAULT",)], marked

    step("privileges on objects that existed before PREPARE")
    objects = {k: {r[0] for r in before[k]} for k in ("owners", "grants", "columns", "functions")}
    objects["columns"] = objects["owners"]
    removed, added = compare_privileges(before, privileges(su), "after FINALIZE", objects)
    assert not removed, removed
    # the only changes revisions make to existing objects: the revision-table read, and the one new column's grant
    new_columns = [("rce_ingestion_runs", "assessment_metadata", "docuaction_app", "UPDATE")]
    if base.HEAD == "20261207_intake_snapshot_writer":
        new_columns.append(("rce_source_intakes", "source_metadata", "docuaction_app", "UPDATE"))
    assert added == {"grants": [("alembic_version", "docuaction_app", "SELECT", False)],
                     "columns": sorted(new_columns)}, added

    with su.begin() as c:
        c.execute(text("insert into bulletin_recipients (id,agency_id,email,active) values "
                       "('after-restore-point','a','later@synthetic.invalid',true)"))
    step("previous application on the migrated schema")
    compare_runs(baseline, run_old_app("head", URL, su, str(app_dir)), "migrated schema", "head")

    step("current application on the migrated schema")
    before_current = tables_of(su)
    current_results, current_errors = run_old_app("current", URL, su, base.REPO, signup=False, python=sys.executable)
    assert tables_of(su) == before_current, "the current application must create no table"
    changed = {k: (baseline[0][k], v) for k, v in current_results.items() if k in baseline[0] and baseline[0][k] != v}
    print(f"  shared requests with another status than the previous application: {changed}")
    failures = isolation.current_failures(baseline[0], current_results)
    if failures:
        findings.append(f"current application: failing requests: {failures}")
    unexpected = isolation.new_diagnostics(baseline[1], current_errors)
    if unexpected:
        findings.append(f"current application: schema/permission diagnostics: {unexpected}")

    step("rollback drill: restore the restore-point dump into a new database")
    admin(f'create database "{DRILL}"')
    admin(f'grant connect on database "{DRILL}" to docuaction_app')
    # The seeded rows were inserted with foreign keys off, so some point nowhere and those constraints cannot be
    # re-created. That is the only error tolerated.
    restore = subprocess.run([*IN_SERVER, "pg_restore", "-d", DRILL_URL, dump], capture_output=True, text=True)
    errors = [line for line in restore.stderr.splitlines() if "ERROR:" in line]
    other = [line for line in errors if "violates foreign key constraint" not in line]
    assert not other and (restore.returncode == 0 or errors), (restore.returncode, other[:5], restore.stderr[-1500:])
    print(f"pg_restore: {len(errors)} foreign keys not re-created (artificial orphan rows); no other error")
    drill = base._eng(DRILL_URL)
    with drill.connect() as c:
        assert base._version(c) == [base.START]
    restored_columns = {t: c for t, c in base._columns_by_table(drill).items() if t != "alembic_version"}
    assert row_hashes(drill, restored_columns) == at_restore_point, "restored rows differ from the restore point"
    removed, added = compare_privileges(before, privileges(drill), "restored database")
    if removed or added:
        findings.append(f"restore drill: privileges differ: removed={removed} added={added}")
    with drill.connect() as c:
        written_later = c.execute(text("select count(*) from bulletin_recipients where id = 'after-restore-point'")).scalar()
    assert written_later == 0, "a write made after the restore point cannot be in the restored copy"
    print("writes made after the restore point are absent from the restored database (expected data loss)")
    compare_runs(baseline, run_old_app("restored", DRILL_URL, drill, str(app_dir)), "restored database", "restored")

    step("result")
    if findings:
        for f in findings:
            print("FINDING:", f)
        raise SystemExit(f"REHEARSAL: {len(findings)} finding(s)")
    print("REHEARSAL: PASS")


if __name__ == "__main__":
    main()
