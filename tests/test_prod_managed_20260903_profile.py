"""Static safety properties of the 20260903_delivery_grants managed profile. No database."""
import ast
import datetime
import importlib.util
import io
import os
import re
import subprocess
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROFILE = os.path.join(REPO, "scripts", "prod_managed_profile_20260903.py")


def _read(*parts):
    return io.open(os.path.join(REPO, *parts), encoding="utf-8").read()


def _code():
    tree = ast.parse(_read("scripts", "prod_managed_profile_20260903.py"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant) \
                    and isinstance(body[0].value.value, str):
                body.pop(0)
    return ast.unparse(tree)


def _func(name):
    return _code().split(f"def {name}(", 1)[1].split("\ndef ", 1)[0]


def _module():
    spec = importlib.util.spec_from_file_location("profile_under_test", PROFILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_no_destructive_sql_stamp_or_role_creation():
    up = _code().upper()
    for banned in ("DROP TABLE", "DROP ROLE", "DROP TRIGGER", "TRUNCATE TABLE", "REASSIGN OWNED", "DELETE FROM",
                   "UPDATE ALEMBIC_VERSION", "INSERT INTO", "CREATE ROLE", "ALTER ROLE", "STAMP", "CREATE_ALL"):
        assert banned not in up, banned


def test_every_write_statement_is_a_literal_and_exactly_the_pinned_set():
    tree = ast.parse(_read("scripts", "prod_managed_profile_20260903.py"))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "text"]
    assert all(isinstance(c.args[0], ast.Constant) for c in calls), "no composed SQL"
    writes = sorted(c.args[0].value for c in calls if c.args[0].value.split()[0] in ("GRANT", "REVOKE", "ALTER"))
    altered = ("rce_curated_records", "tefca_reg_entities", "tefca_entity_contacts", "rce_issues",
               "report_export_jobs", "review_records")
    expected = ["GRANT USAGE ON SCHEMA public TO docuaction_owner", "GRANT CREATE ON SCHEMA public TO docuaction_owner",
                "REVOKE USAGE ON SCHEMA public FROM docuaction_owner",
                "REVOKE CREATE ON SCHEMA public FROM docuaction_owner",
                "GRANT INSERT ON public.tefca_reg_audit_log TO docuaction_owner",
                "REVOKE INSERT ON public.tefca_reg_audit_log FROM docuaction_owner"]
    for t in ("audit_logs", "tefca_entity_versions", "tefca_entity_relationships"):
        expected += [f"GRANT REFERENCES ON public.{t} TO docuaction_owner",
                     f"REVOKE REFERENCES ON public.{t} FROM docuaction_owner"]
    for t in altered:
        expected += [f"ALTER TABLE public.{t} OWNER TO docuaction_owner",
                     f"ALTER TABLE public.{t} OWNER TO docuaction_app",
                     f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{t} TO docuaction_app"]
    assert writes == sorted(expected)
    module = _module()
    for key, (kind, name, privilege, grant, revoke) in module._TEMPORARY_GRANTS.items():
        target = "SCHEMA public" if kind == "schema" else f"public.{name}"
        assert str(grant) == f"GRANT {privilege} ON {target} TO docuaction_owner", key
        assert str(revoke) == f"REVOKE {privilege} ON {target} FROM docuaction_owner", key
    for mapping in (module._TO_OWNER, module._APP_DML, module._TO_APP):
        for table, statement in mapping.items():
            assert f"public.{table} " in str(statement), "each key runs the statement for its own table"


def test_pinned_sets():
    m = _module()
    assert m.START_REVISION == "20260903_delivery_grants"
    assert m.TARGETS == ("20261205_usps_call_quota", "20261207_intake_snapshot_writer")
    assert 'command.upgrade(config, "head")' not in _func("managed_migrate"), "never an unpinned head"
    assert set(m.CHAIN_ALTERS) == {"rce_curated_records", "tefca_reg_entities", "tefca_entity_contacts",
                                   "rce_issues", "report_export_jobs", "review_records"}
    assert set(m.CHAIN_REFERENCES) == {"audit_logs", "tefca_entity_versions", "tefca_entity_relationships"}
    assert m.TEMPORARY_INSERT_TABLE == "tefca_reg_audit_log"
    assert not m.CHAIN_CREATES & m.PRESENT_AT_START


def test_each_write_step_is_gated_and_dry_run_is_default():
    code = _code()
    for flag in ("prepare", "migration", "finalize", "abort"):
        assert f"if not args.i_understand_{flag}_writes:" in code
    gate = _func("gate")
    for banned in ("GRANT ", "REVOKE", "OWNER TO", "ALTER ", "command.upgrade", "_TEMPORARY_GRANTS", "_TO_", "_APP_DML", "_write_record", "_STORE_RECORD"):
        assert banned not in gate, f"the gate must be read-only ({banned!r})"
    migrate = _func("managed_migrate")
    assert "gate(conn, after_prepare=True)" in migrate and "_prove_managed_migration_identity" in migrate
    assert "resume_gate(conn, resume_from)" in migrate
    assert "DB_MIGRATION_EXPECTED_CURRENT" in migrate, "the writing connection rechecks the revision"
    for name in ("_TO_OWNER", "_TO_APP", "_TEMPORARY_GRANTS", "_APP_DML", "_write_record"):
        assert name not in migrate, name
    finalize = _func("finalize")
    assert finalize.index("if rows != heads") < finalize.index("finalize_ownership"), "head check before any change"
    assert finalize.count("engine.begin()") == 1 and "_SameTransaction(conn)" in finalize, "one transaction"


def test_the_target_is_stated_never_defaulted():
    m = _module()
    for bad in (None, "", "head", "none", "20261130_iqvia_flg07_outcome"):
        with pytest.raises(SystemExit, match="never inferred"):
            m._require_stated_target(bad)
    head = m._pinned_target()
    m._require_stated_target(head)
    other = next(t for t in m.TARGETS if t != head)
    with pytest.raises(SystemExit, match="not the head of this checkout"):
        m._require_stated_target(other)
    with pytest.raises(SystemExit, match="was prepared for target"):
        m._require_recorded_target({"target": other})
    workflow = _read(".github", "workflows", "prod-migration.yml")
    choice = workflow.split("      target_revision:", 1)[1].split("      resume_from:", 1)[0]
    assert "default: none" in choice and all(f"- {t}" in choice for t in m.TARGETS)
    assert workflow.count('--target-revision "$TARGET_REVISION"') == 3


def test_the_chain_is_never_repaired_outside_alembic():
    code = _code()
    assert "run_chain_and_verify" not in code and "create_all" not in code


def test_resume_is_limited_to_the_revisions_the_chain_commits_at():
    versions = os.path.join(REPO, "alembic", "versions")
    commits_before = set()
    for name in os.listdir(versions):
        if not name.endswith(".py") or name[:8] <= "20260903":
            continue
        source = _read("alembic", "versions", name)
        if "autocommit_block():" in source:
            commits_before.add(re.search(r"""^down_revision[^=]*=\s*["']([^"']+)""", source, re.M).group(1))
    assert commits_before == set(_module().RESUME_REVISIONS), "a new concurrent revision needs its resume point reviewed"
    workflow = _read(".github", "workflows", "prod-migration.yml")
    for revision in _module().RESUME_REVISIONS:
        assert f"--managed-resume --i-understand-migration-writes --expected-current {revision}" in workflow


def test_restore_point_must_be_a_recent_utc_time():
    parse = _module().parse_restore_point
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    assert parse(stamp) == stamp
    for bad in (None, "", "yesterday", stamp[:-1], (now - datetime.timedelta(days=2)).isoformat(),
                (now + datetime.timedelta(hours=1)).isoformat(),
                (now + datetime.timedelta(minutes=4)).isoformat(),
                now.astimezone(datetime.timezone(datetime.timedelta(hours=2))).isoformat()):
        with pytest.raises(SystemExit):
            parse(bad)


def test_the_owner_move_for_segregation_of_duties_stays_a_manual_step():
    code = _code()
    assert "SOD_DB_OWNERSHIP_PREREQUISITE.sql" in code and "open(" not in code
    assert "review_decision_events" not in " ".join(_module().CHAIN_ALTERS)


def test_workflow_offers_a_fixed_choice_of_profiles_and_pins_each():
    workflow = _read(".github", "workflows", "prod-migration.yml")
    assert "type: choice" in workflow
    assert "- 20260829_report_artifacts" in workflow and "- 20260903_delivery_grants" in workflow
    assert ("scripts/prod_managed_profile_20260903.py --managed-migrate --i-understand-migration-writes "
            "--expected-revision 20260903_delivery_grants") in workflow
    assert "--expected-revision $" not in workflow and '--expected-revision "$' not in workflow


def test_migration_environment_lock_timeout_is_opt_in():
    env = _read("alembic", "env.py")
    assert 'os.getenv("DB_MIGRATION_LOCK_TIMEOUT", "")' in env and "if lock_timeout:" in env


def test_fixture_jobs_check_out_full_history():
    """The fixture exports an older commit; a shallow checkout cannot."""
    for workflow, job in (("convergence-fixture.yml", "fixture:"), ("pr-tests.yml", "postgres-conv:")):
        body = _read(".github", "workflows", workflow)
        assert "fetch-depth: 0" in body.split(job, 1)[1].split("\n      - uses: actions/setup-python", 1)[0], workflow


def test_one_migration_at_a_time():
    lines = [line.strip() for line in _read(".github", "workflows", "prod-migration.yml").splitlines()]
    at = lines.index("concurrency:")
    assert lines[at + 1:at + 3] == ["group: prod-database-migration", "cancel-in-progress: false"]
    source = _read("scripts", "prod_managed_profile_20260903.py")
    assert source.count("with step_lock(sync_url):") == 5, "every writing step holds the lock"


def _isolation():
    spec = importlib.util.spec_from_file_location("rehearsal_isolation_under_test",
                                                  os.path.join(REPO, "tests", "rehearsal_isolation.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_rehearsal_application_cannot_be_pointed_at_a_deployed_system(tmp_path):
    iso = _isolation()
    env = iso.application_env("postgresql://docuaction_app:x@127.0.0.1:5432/r", str(tmp_path), str(tmp_path / "guard"), 8765)
    assert env["QA_BASE_URL"] == env["API_PUBLIC_URL"] == "http://127.0.0.1:8765"
    for bad in ("https://api-prod.docuaction.io", "postgresql://a:b@x.postgres.database.azure.com/postgres",
                "https://example.org"):
        with pytest.raises(SystemExit, match="rehearsal isolation"):
            iso.assert_isolated(dict(env, QA_BASE_URL=bad))


def test_rehearsal_guard_refuses_and_records_outbound_connections(tmp_path):
    iso = _isolation()
    env = iso.application_env("postgresql://docuaction_app:x@127.0.0.1:5432/r", str(tmp_path), str(tmp_path / "guard"), 8765)
    probe = ("import socket\n"
             "for host in ('example.org', 'api-prod.docuaction.io', '127.example.org'):\n"
             "    try:\n"
             "        socket.create_connection((host, 443), timeout=2)\n"
             "    except OSError as error:\n"
             "        print(error)\n")
    done = subprocess.run([sys.executable, "-c", probe], env=dict(env, SYSTEMROOT=os.environ.get("SYSTEMROOT", "")),
                          capture_output=True, text=True, timeout=60)
    assert done.stdout.count("outbound connection refused") == 3, done.stdout + done.stderr
    with pytest.raises(SystemExit, match="deployed system"):
        iso.check_egress(env["REHEARSAL_EGRESS_LOG"])


def test_rehearsal_compares_diagnostics_by_identity_and_count():
    iso = _isolation()
    base = iso.diagnostics('relation "migration_projects" does not exist')
    swapped = iso.diagnostics("permission denied for table users")
    assert sum(base.values()) == sum(swapped.values()) and iso.new_diagnostics(base, swapped)
    assert iso.new_diagnostics(base, base + base) and not iso.new_diagnostics(base, base)
    assert not iso.new_diagnostics(base, {})


def test_rehearsal_diagnostic_names_keep_their_digits():
    iso = _isolation()
    one = iso.diagnostics('relation "stage_1" does not exist')
    two = iso.diagnostics('relation "stage_2" does not exist')
    assert iso.new_diagnostics(one, two)


def test_rehearsal_current_application_failures_are_findings():
    iso = _isolation()
    before = {"GET me": 200, "GET /a": 200, "GET /b": 500, "GET /c": 200}
    assert not iso.current_failures(before, dict(before, **{"GET /c": 403, "GET /new": 404}))
    for change in ({"GET /a": 500}, {"GET /new": 503}, {"GET /c": "timeout"}, {"GET me": 401}):
        assert iso.current_failures(before, dict(before, **change)), change


def test_rehearsal_write_probe_must_succeed():
    iso = _isolation()
    iso.require_write(200, 1, "ok")
    for status, rows in ((500, 0), (200, 0), (403, 0), ("timeout", 0), (None, 1)):
        with pytest.raises(SystemExit, match="write probe failed"):
            iso.require_write(status, rows, "x")


# ---- 2026-12-13: superuser URL must be loopback; a request may not silently disappear; path filter --------

@pytest.mark.parametrize("url", [
    "postgresql://postgres:x@127.0.0.1:5432/postgres", "postgresql://postgres:x@localhost:5433/postgres",
    "postgresql://postgres:x@127.0.0.9/postgres", "postgresql://postgres:x@[::1]:5432/postgres"])
def test_rehearsal_superuser_url_may_be_loopback(url):
    _isolation().require_loopback_url(url)


@pytest.mark.parametrize("url", [
    "postgresql://a:b@docuaction-db-geo.postgres.database.azure.com/postgres", "postgresql://a:b@10.0.0.5/postgres",
    "postgresql://a:b@db.internal:5432/postgres", "postgresql://a:b@127.example.org/postgres", "", None,
    "postgresql://a:b@localhost/postgres?host=db.internal", "postgresql://a:b@127.0.0.1/p?sslmode=x&hostaddr=10.0.0.5",
    "postgresql://a:b@localhost/postgres?service=shared"])
def test_rehearsal_superuser_url_off_this_machine_is_refused_before_any_drop(url):
    with pytest.raises(SystemExit, match="must name a loopback address"):
        _isolation().require_loopback_url(url)
    source = _read("tests", "rehearsal_previous_app_20260903.py")
    assert source.index("isolation.require_loopback_url(SU)") < source.index("drop database")
    build = _read("tests", "test_prod_managed_20260903_integration.py")
    assert build.index("rehearsal_isolation.require_loopback_url(url)") < build.index("DROP ROLE IF EXISTS")
    shared = _read("tests", "test_prod_convergence_integration.py")
    assert shared.index("rehearsal_isolation.require_loopback_url(SU)") < shared.index("def ")


def test_rehearsal_request_missing_from_a_later_run_is_a_finding_unless_declared():
    iso = _isolation()
    baseline = {"POST signup": 200, "POST login": 200, "GET /api/a": 200, "GET /api/tefca/x": 200}
    assert iso.missing_requests(baseline, dict(baseline)) == []
    assert iso.missing_requests(baseline, {"POST login": 200, "GET /api/a": 200, "GET /api/tefca/x": 500}) == []
    later = {"POST login": 200, "GET /api/a": 200}
    assert iso.missing_requests(baseline, later) == ["GET /api/tefca/x"]
    assert iso.missing_requests(baseline, later, ["GET /api/tefca/x"]) == []
    source = _read("tests", "rehearsal_previous_app_20260903.py")
    assert source.count("isolation.missing_requests(ref, got, declared_skips.get(run_label, ()))") == 1


def test_rehearsal_reruns_when_the_runbook_or_its_checks_change():
    workflow = _read(".github", "workflows", "convergence-fixture.yml")
    for path in ("docs/SOD_DB_OWNERSHIP_PREREQUISITE.sql", "tests/test_prod_managed_20260903_profile.py",
                 "tests/test_sod_ownership_convergence_2026_10_12.py", "requirements.txt", "alembic.ini",
                 "scripts/ci/**", "scripts/prod_managed_profile_20260903.py"):
        assert f"      - '{path}'" in workflow, path
