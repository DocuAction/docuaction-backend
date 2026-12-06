"""scripts/ci/scanner_exceptions.py: reviewed, time-boxed scanner exceptions.

Pure tests: no network, no scanner. Pins that the committed register is empty,
that an exception needs every governance field, and that an expired, too-long
or malformed entry fails rather than lapsing into "ignored".
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest

from scripts.ci import scanner_exceptions as se

TODAY = dt.date(2026, 12, 5)
REPO = Path(__file__).resolve().parents[1]


def _entry(**over):
    e = {"id": "GHSA-3qf3-8w2g-rqmx", "package": "example-pkg",
         "justification": "Reachable path is pinned to a single algorithm; fix tracked in a PR.",
         "owner": "owner-login", "approved_on": "2026-12-01", "expires": "2027-01-15"}
    e.update(over)
    return e


def _write(tmp_path, entries):
    p = tmp_path / "ex.json"
    p.write_text(json.dumps({"pip_audit": entries}), encoding="utf-8")
    return p


def test_committed_register_exists_and_is_empty():
    doc = json.loads((REPO / ".github/security-exceptions.json").read_text(encoding="utf-8"))
    assert doc["pip_audit"] == []
    assert se.load(REPO / ".github/security-exceptions.json", TODAY) == []


def test_missing_file_means_no_exceptions(tmp_path):
    assert se.load(tmp_path / "absent.json", TODAY) == []


def test_valid_entry_becomes_ignore_vuln_args(tmp_path, capsys):
    p = _write(tmp_path, [_entry()])
    assert se.main(["pip-audit-args", "--file", str(p), "--today", "2026-12-05"]) == 0
    assert capsys.readouterr().out.split() == ["--ignore-vuln", "GHSA-3qf3-8w2g-rqmx"]


@pytest.mark.parametrize("field", se.REQUIRED)
def test_every_governance_field_is_required(tmp_path, field):
    p = _write(tmp_path, [_entry(**{field: ""})])
    with pytest.raises(se.ExceptionFileError, match=field):
        se.load(p, TODAY)


@pytest.mark.parametrize("over,needle", [
    ({"expires": "2026-12-04"}, "EXPIRED"),
    ({"approved_on": "2026-09-01", "expires": "2026-12-31"}, "exceeds 90"),
    ({"expires": "2026-11-30", "approved_on": "2026-12-01"}, "after approved_on"),
    ({"approved_on": "2026-12-10", "expires": "2027-01-10"}, "future"),
    ({"id": "not-an-advisory"}, "not a GHSA"),
    ({"justification": "because"}, "justification shorter"),
    ({"expires": "next month"}, "ISO date"),
])
def test_bad_entries_fail_closed(tmp_path, over, needle):
    p = _write(tmp_path, [_entry(**over)])
    with pytest.raises(se.ExceptionFileError, match=needle):
        se.load(p, TODAY)


def test_duplicate_ids_rejected(tmp_path):
    p = _write(tmp_path, [_entry(), _entry()])
    with pytest.raises(se.ExceptionFileError, match="duplicate"):
        se.load(p, TODAY)


def test_invalid_file_exits_nonzero(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{not json", encoding="utf-8")
    assert se.main(["pip-audit-args", "--file", str(p)]) == 2
    p.write_text(json.dumps({"pip_audit": {}}), encoding="utf-8")
    assert se.main(["validate", "--file", str(p)]) == 2


# ── workflow wiring (FS-14 / FS-16): scanners fail closed, never "skip green" ──

yaml = pytest.importorskip("yaml")


def _wf(name):
    return yaml.safe_load((REPO / ".github/workflows" / name).read_text(encoding="utf-8"))


def test_security_scan_has_no_success_overrides_and_every_scanner_reports():
    steps = _wf("security-scan.yml")["jobs"]["sast"]["steps"]
    assert not any("|| true" in s.get("run", "") for s in steps), "no success override in any step"
    names = [s.get("name", "") for s in steps]
    for scanner in ("Bandit", "pip-audit", "Semgrep", "Gitleaks secrets scan", "Generate SBOM"):
        step = next(s for s in steps if s.get("name", "").startswith(scanner))
        assert "!cancelled()" in step.get("if", ""), f"{scanner} must run after an earlier red scanner"
        assert not step.get("continue-on-error"), scanner
    assert any(n.startswith("Validate scanner exceptions") for n in names)
    bandit = next(s for s in steps if s.get("name", "").startswith("Bandit"))
    assert " -ll " in bandit["run"], "the declared Bandit threshold (-ll) must not be lowered"


def test_stackhawk_missing_configuration_fails_not_skips():
    steps = _wf("stackhawk-scan.yml")["jobs"]["stackhawk"]["steps"]
    gate = next(s for s in steps if s.get("id") == "gate")
    assert "NOT EXECUTED: missing configuration" in gate["run"]
    assert "exit 1" in gate["run"]
    scan = next(s for s in steps if s.get("name") == "Run StackHawk scan")
    assert not scan.get("continue-on-error")
    assert not any("secrets." in s.get("run", "") for s in steps), "no secrets interpolated into run scripts"


# ── Bandit: inline `# nosec` markers must match the register's `bandit` entries ──

def _bandit_entry(**over):
    e = {"id": "BEX-B608-01", "rule": "B608", "path": "pkg/q.py", "occurrences": 1,
         "justification": "Only a module constant is interpolated; every value is bound.",
         "compensating_controls": "Checked against the inline markers on every scan run.",
         "owner": "owner-login", "recorded_on": "2026-12-01", "expires": "2027-01-15"}
    e.update(over)
    return e


MARKED = 'Q = f"SELECT 1 FROM {T}"  # nosec B608  # BEX-B608-01: constant table name only\n'


def _tree(tmp_path, body=MARKED, entries=None):
    root = tmp_path / "pkg"
    root.mkdir()
    (root / "q.py").write_text('T = "t"\n' + body, encoding="utf-8")
    reg = tmp_path / "ex.json"
    reg.write_text(json.dumps({"pip_audit": [], "bandit": [_bandit_entry()] if entries is None else entries}),
                   encoding="utf-8")
    return reg, root


def _validate(reg, root):
    return se.main(["validate", "--file", str(reg), "--today", "2026-12-05", "--source-root", str(root)])


def test_committed_bandit_entries_match_the_inline_markers_exactly():
    reg = REPO / ".github/security-exceptions.json"
    entries = se.load_bandit(reg, TODAY)
    se.check_bandit_markers(entries, REPO / "app")          # raises on any drift
    found, problems = se.find_nosec_markers(REPO / "app")
    assert problems == []
    assert len(found) == sum(e["occurrences"] for e in entries)
    assert {rule for _, _, rule, _ in found} <= {"B608", "B108"}, "only the reviewed rules are suppressed"


def test_matching_marker_and_entry_validate(tmp_path, capsys):
    reg, root = _tree(tmp_path)
    assert _validate(reg, root) == 0
    out = capsys.readouterr().out
    assert "1 valid Bandit entry covering 1 inline marker(s)" in out
    assert "BEX-B608-01 is PENDING OWNER APPROVAL" in out      # an unapproved entry is never silent


def test_approved_entry_prints_no_pending_warning(tmp_path, capsys):
    reg, root = _tree(tmp_path, entries=[_bandit_entry(approval_status="approved")])
    assert _validate(reg, root) == 0
    assert "PENDING OWNER APPROVAL" not in capsys.readouterr().out


@pytest.mark.parametrize("body,needle", [
    ('Q = f"SELECT 1 FROM {T}"  # nosec\n', "nosec marker must read"),                       # bare: every rule
    ('Q = f"SELECT 1 FROM {T}"  # nosec B608\n', "nosec marker must read"),                  # no register id
    ('Q = f"SELECT 1 FROM {T}"  # nosec B608,B324  # BEX-B608-01: two rules at once\n', "nosec marker must read"),
    ('Q = f"SELECT 1 FROM {T}"  # nosec B608  # BEX-B608-09: constant table name only\n', "not in the register"),
    ('Q = f"SELECT 1 FROM {T}"  # nosec B324  # BEX-B608-01: constant table name only\n', "which covers B608"),
    (MARKED + MARKED, "the code has 2"),                                                     # count drifted up
    ('Q = "SELECT 1"\n', "the code has 0"),                                                  # stale entry
])
def test_marker_and_register_drift_fails_closed(tmp_path, capsys, body, needle):
    reg, root = _tree(tmp_path, body)
    assert _validate(reg, root) == 2
    assert needle in capsys.readouterr().err


def test_marker_in_another_file_than_the_entry_names_fails(tmp_path, capsys):
    reg, root = _tree(tmp_path, entries=[_bandit_entry(path="pkg/other.py")])
    assert _validate(reg, root) == 2
    assert "which covers pkg/other.py" in capsys.readouterr().err


def test_the_word_nosec_inside_a_string_is_not_a_marker(tmp_path):
    reg, root = _tree(tmp_path, 'DOC = "write # nosec B608 beside the line"\n', entries=[])
    assert _validate(reg, root) == 0


@pytest.mark.parametrize("field", se.BANDIT_REQUIRED)
def test_every_bandit_governance_field_is_required(tmp_path, field):
    reg, _ = _tree(tmp_path, entries=[_bandit_entry(**{field: ""})])
    with pytest.raises(se.ExceptionFileError, match=field):
        se.load_bandit(reg, TODAY)


@pytest.mark.parametrize("over,needle", [
    ({"expires": "2026-12-04"}, "EXPIRED"),
    ({"recorded_on": "2026-09-01", "expires": "2026-12-31"}, "exceeds 90"),
    ({"recorded_on": "2026-12-10", "expires": "2027-01-10"}, "future"),
    ({"id": "B608-anything"}, "not of the form"),
    ({"rule": "B324"}, "does not match rule"),
    ({"occurrences": 0}, "missing occurrences"),
    ({"occurrences": "3"}, "positive integer"),
    ({"justification": "false positive"}, "justification shorter"),
    ({"compensating_controls": "none"}, "compensating_controls shorter"),
    ({"path": "./pkg/q.py"}, "repo-relative"),
])
def test_bad_bandit_entries_fail_closed(tmp_path, over, needle):
    reg, _ = _tree(tmp_path, entries=[_bandit_entry(**over)])
    with pytest.raises(se.ExceptionFileError, match=needle):
        se.load_bandit(reg, TODAY)


def test_expired_bandit_entry_turns_validate_red(tmp_path, capsys):
    reg, root = _tree(tmp_path)
    assert se.main(["validate", "--file", str(reg), "--today", "2027-01-16", "--source-root", str(root)]) == 2
    assert "EXPIRED" in capsys.readouterr().err


def test_bandit_scan_command_has_no_skip_or_exclude():
    steps = _wf("security-scan.yml")["jobs"]["sast"]["steps"]
    run = next(s for s in steps if s.get("name", "").startswith("Bandit"))["run"]
    for flag in ("--skip", " -s ", "--exclude", " -x ", "--ignore-nosec", "--confidence-level", " -i"):
        assert flag not in run, f"Bandit must not be narrowed with {flag.strip()}"
