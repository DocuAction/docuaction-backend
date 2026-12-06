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
