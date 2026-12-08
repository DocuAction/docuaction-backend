"""CI gate scripts: findings from the review of backend PR #285."""
import ast
import datetime as dt
import json
import os
import sys

import pytest

CI = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "ci")
sys.path.insert(0, CI)
import image_sbom_check as chk  # noqa: E402
import isolate_and_judge as judge  # noqa: E402
import scanner_exceptions as se  # noqa: E402

TODAY = dt.date(2026, 12, 7)


def _approved(**over):
    e = {"id": "GHSA-3qf3-8w2g-rqmx", "package": "example-pkg",
         "justification": "Reachable path is pinned to a single algorithm; fix tracked in a PR.",
         "owner": "owner-login", "approval_status": "approved", "approved_by": "A Person",
         "approved_on": "2026-12-01", "expires": "2027-01-15"}
    e.update(over)
    return e


@pytest.mark.parametrize("who", [True, 12345, ["A Person"], None, ""])
def test_only_a_written_name_approves(who):
    assert se.unapproved([_approved(approved_by=who)], TODAY, "pip_audit")


def test_validate_fails_on_an_unapproved_pip_audit_entry(tmp_path, capsys):
    (tmp_path / "app").mkdir()
    register = tmp_path / "ex.json"
    argv = ["validate", "--file", str(register), "--today", TODAY.isoformat(),
            "--source-root", str(tmp_path / "app")]
    register.write_text(json.dumps({"pip_audit": [_approved()]}), encoding="utf-8")
    assert se.main(argv) == 0
    register.write_text(json.dumps({"pip_audit": [_approved(approval_status="pending")]}), encoding="utf-8")
    assert se.main(argv) == se.EXIT_NOT_APPROVED
    assert "pip_audit entry" in capsys.readouterr().err


@pytest.mark.parametrize("source,changed", [
    ('Q = """a\n\nb"""\n', 'Q = """a\nb"""\n'),
    ('Q = """a   \nb"""\n', 'Q = """a\nb"""\n'),
    ('Q = f"""a\n\n{1}"""\n', 'Q = f"""a\n{1}"""\n'),
])
def test_whitespace_inside_a_string_literal_is_part_of_the_fingerprint(source, changed):
    assert se._normalised(source, 1, 9) != se._normalised(changed, 1, 9)


def test_whitespace_and_comments_outside_strings_are_still_ignored():
    assert se._normalised('A = 1   # why\n\nB = 2\n', 1, 9) == se._normalised('A = 1\nB = 2\n', 1, 9)


@pytest.mark.parametrize("pattern", ["X", "[*X]", "{**X}", "str() as X"])
def test_a_match_capture_counts_as_a_binding(pattern):
    tree = ast.parse(f"X = 'a'\nmatch value:\n    case {pattern}:\n        pass\n")
    assert len(se._module_bindings(tree)["X"]) == 2


@pytest.mark.parametrize("source", [
    'A_SQL = " ".join (["SELECT", "1"])\n',
    'A_SQL = (" ".join  # assemble\n         (["SELECT", "1"]))\n',
    'A_SQL = (" "\n         .join(["SELECT", "1"]))\n',
])
def test_composed_prefilter_does_not_depend_on_the_spelling_of_the_call(tmp_path, source):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "q.py").write_text(source, encoding="utf-8")
    found, problems = se.find_composed_statements([tmp_path / "app"])
    assert found or problems


def _report(matches):
    return {"matches": matches, "descriptor": {"name": "grype", "version": "1"},
            "distro": {"name": "debian", "version": "13"}}


def _match(severity, state, namespace):
    return {"vulnerability": {"id": "CVE-2026-1", "severity": severity, "namespace": namespace,
                              "fix": {"state": state}},
            "artifact": {"name": "libx", "version": "1", "type": "deb"}}


@pytest.mark.parametrize("bad", ["text", {}, {"vulnerability": {"id": "CVE-2026-1"}},
                                 {"artifact": {"name": "libx"}}])
def test_a_malformed_match_is_not_a_passing_scan(bad):
    with pytest.raises(chk.CheckError):
        chk.evaluate_gate(_report([bad]), [])


def test_a_fixed_match_with_no_severity_is_not_a_passing_scan():
    match = _match("High", "fixed", "debian")
    del match["vulnerability"]["severity"]
    with pytest.raises(chk.CheckError, match="no severity"):
        chk.evaluate_gate(_report([match]), [])


def test_a_fixed_high_is_not_dropped_behind_another_namespace():
    result = chk.evaluate_gate(_report([_match("Low", "unknown", "nvd"), _match("High", "fixed", "debian")]), [])
    assert result["status"] == "FAIL"


def test_a_failing_case_is_not_hidden_by_a_passing_one_with_the_same_normalised_id(tmp_path):
    cases = ('<testcase classname="tests.test_a" name="t[11111111-1111-4111-8111-111111111111]">'
             '<failure message="boom"/></testcase>'
             '<testcase classname="tests.test_a" name="t[22222222-2222-4222-8222-222222222222]"/>')
    report = tmp_path / "j.xml"
    report.write_text(f"<testsuites><testsuite>{cases}</testsuite></testsuites>", encoding="utf-8")
    assert [state for state, _ in judge.outcomes(str(report)).values()] == ["failed"]
