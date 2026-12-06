"""scripts/ci/scanner_exceptions.py: reviewed, time-boxed scanner exceptions.

Pure tests: no network, no scanner. Pins that the committed register is empty,
that an exception needs every governance field, and that an expired, too-long
or malformed entry fails rather than lapsing into "ignored".
"""

from __future__ import annotations

import datetime as dt
import json
import re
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

MARKED = 'Q = f"SELECT 1 FROM {T}"  # nosec B608  # BEX-B608-01: constant table name only\n'
#: The fingerprint of MARKED inside the file `_tree` writes (statement plus `T`).
MARKED_FINGERPRINT = se.site_fingerprint('T = "t"\n' + MARKED, 2)[1]


def _bandit_entry(**over):
    """A complete, APPROVED entry for the one statement `_tree` writes."""
    e = {"id": "BEX-B608-01", "rule": "B608", "path": "pkg/q.py", "occurrences": 1,
         "sites": [{"symbol": "Q", "fingerprint": MARKED_FINGERPRINT}],
         "justification": "Only a module constant is interpolated; every value is bound.",
         "compensating_controls": "Checked against the inline markers on every scan run.",
         "owner": "owner-login", "recorded_on": "2026-12-01", "expires": "2027-01-15",
         "approval_status": "approved", "approved_by": "owner-login", "approved_on": "2026-12-02"}
    e.update(over)
    return e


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


def _recorded_day(reg):
    """The day the committed entries were recorded: a fixed date, so these tests
    do not turn red by themselves when an entry expires (the scan job owns that)."""
    days = [e["recorded_on"] for e in json.loads(reg.read_text(encoding="utf-8")).get("bandit", [])]
    return dt.date.fromisoformat(max(days)) if days else TODAY


def test_committed_bandit_entries_match_the_inline_markers_exactly():
    reg = REPO / ".github/security-exceptions.json"
    entries = se.load_bandit(reg, _recorded_day(reg))
    se.check_bandit_markers(entries, REPO / "app")          # raises on any drift, fingerprints included
    found, problems = se.find_nosec_markers(REPO / "app")
    assert problems == []
    assert len(found) == sum(e["occurrences"] for e in entries)
    assert {rule for _, _, rule, _ in found} <= {"B608", "B108"}, "only the reviewed rules are suppressed"


def test_matching_approved_marker_and_entry_validate(tmp_path, capsys):
    reg, root = _tree(tmp_path)
    assert _validate(reg, root) == 0
    captured = capsys.readouterr()
    assert "1 valid Bandit entry covering 1 inline marker(s)" in captured.out
    assert "NOT APPROVED" not in captured.err


# ── fail closed: approval ──

@pytest.mark.parametrize("over,needle", [
    ({"approval_status": "pending owner review"}, "approval_status='pending owner review'"),
    ({"approval_status": ""}, "approval_status='not recorded'"),
    ({"approval_status": None}, "approval_status='not recorded'"),
    ({"approval_status": "Approved"}, "only the exact value 'approved' counts"),
    ({"approval_status": " approved"}, "only the exact value 'approved' counts"),
    ({"approval_status": "approved (pending)"}, "only the exact value 'approved' counts"),
    ({"approval_status": True}, "only the exact value 'approved' counts"),
    ({"approved_by": ""}, "approved_by does not name a person"),
    ({"approved_by": "CEO / to be assigned"}, "approved_by does not name a person"),
    ({"approved_on": ""}, "approved_on is not an ISO date"),
    ({"approved_on": "yesterday"}, "approved_on is not an ISO date"),
    ({"approved_on": "2026-12-06"}, "approved_on is in the future"),
    ({"approved_on": "2026-11-30"}, "approval predates what it approves"),
])
def test_an_entry_that_is_not_explicitly_approved_fails_the_scan(tmp_path, capsys, over, needle):
    reg, root = _tree(tmp_path, entries=[_bandit_entry(**over)])
    assert _validate(reg, root) == se.EXIT_NOT_APPROVED == 3
    err = capsys.readouterr().err
    assert "NOT APPROVED" in err and needle in err


def test_an_entry_without_any_approval_fields_fails_the_scan(tmp_path, capsys):
    entry = _bandit_entry()
    for field in ("approval_status", "approved_by", "approved_on"):
        del entry[field]
    reg, root = _tree(tmp_path, entries=[entry])
    assert _validate(reg, root) == 3
    assert "BEX-B608-01: NOT APPROVED" in capsys.readouterr().err


def test_one_unapproved_entry_among_approved_ones_still_fails(tmp_path, capsys):
    second = 'R = f"SELECT 2 FROM {T}"  # nosec B608  # BEX-B608-02: constant table name only\n'
    fp = se.site_fingerprint('T = "t"\n' + MARKED + second, 3)[1]
    entries = [_bandit_entry(),
               _bandit_entry(id="BEX-B608-02", sites=[{"symbol": "R", "fingerprint": fp}],
                             approval_status="pending owner review")]
    reg, root = _tree(tmp_path, MARKED + second, entries=entries)
    assert _validate(reg, root) == 3
    err = capsys.readouterr().err
    assert "BEX-B608-02: NOT APPROVED" in err and "BEX-B608-01: NOT APPROVED" not in err


def test_the_validator_has_no_way_to_write_an_approval():
    source = (REPO / "scripts/ci/scanner_exceptions.py").read_text(encoding="utf-8")
    for needle in ("write_text", "write_bytes", "json.dump", 'open(', "--approve"):
        assert needle not in source


def test_the_committed_register_passes_only_when_every_entry_is_approved(capsys, monkeypatch):
    """Whatever the register's state, the exit code tells the truth about it."""
    monkeypatch.chdir(REPO)
    reg = REPO / ".github/security-exceptions.json"
    today = _recorded_day(reg)
    pending = (se.unapproved(se.load_bandit(reg, today), today)
               + se.unapproved(se.load_semgrep(reg, today), today, "semgrep"))
    code = se.main(["validate", "--file", str(reg), "--today", today.isoformat(),
                    "--source-root", str(REPO / "app")])
    assert code == (3 if pending else 0)
    capsys.readouterr()


# ── fail closed: a marked statement that changed since it was reviewed ──

@pytest.mark.parametrize("body", [
    'Q = f"SELECT 1 FROM {T} WHERE 1=1"  # nosec B608  # BEX-B608-01: constant table name only\n',   # text
    'Q = f"SELECT 1 FROM {T}" + T  # nosec B608  # BEX-B608-01: constant table name only\n',          # new operand
    'Q = f"SELECT 1 FROM  {T}"  # nosec B608  # BEX-B608-01: constant table name only\n',             # one space, inside the SQL
    'Q = f"SELECT 1 FROM {len}"  # nosec B608  # BEX-B608-01: constant table name only\n',            # another name
])
def test_a_changed_statement_fails_until_re_reviewed(tmp_path, capsys, body):
    reg, root = _tree(tmp_path, body)
    assert _validate(reg, root) == 2
    assert "CHANGED since it was reviewed" in capsys.readouterr().err


def test_a_change_to_an_interpolated_definition_fails(tmp_path, capsys):
    """The statement is untouched; the fragment it embeds is not."""
    reg, root = _tree(tmp_path)
    (root / "q.py").write_text('T = input()\n' + MARKED, encoding="utf-8")
    assert _validate(reg, root) == 2
    assert "CHANGED since it was reviewed" in capsys.readouterr().err


def test_a_change_two_definitions_away_fails(tmp_path, capsys):
    body = 'S = "s"\nT = S + "t"\n' + MARKED
    reg, root = _tree(tmp_path)
    (root / "q.py").write_text(body, encoding="utf-8")
    fp = se.site_fingerprint(body, 3)[1]
    reg.write_text(json.dumps({"pip_audit": [], "bandit": [_bandit_entry(
        sites=[{"symbol": "Q", "fingerprint": fp}])]}), encoding="utf-8")
    assert _validate(reg, root) == 0
    (root / "q.py").write_text(body.replace('S = "s"', 'S = "x"'), encoding="utf-8")
    assert _validate(reg, root) == 2
    assert "CHANGED since it was reviewed" in capsys.readouterr().err


@pytest.mark.parametrize("body", [
    '# a comment above\n\n' + MARKED,                                                              # moved down
    'Q = f"SELECT 1 FROM {T}"    # nosec B608  # BEX-B608-01: a reworded reason, same code\n',      # comment only
    'Q = f"SELECT 1 FROM {T}"  # nosec B608  # BEX-B608-01: constant table name only\n\nZ = 1\n',   # unrelated code
])
def test_moving_or_recommenting_a_statement_does_not_fail(tmp_path, body):
    reg, root = _tree(tmp_path, body)
    assert _validate(reg, root) == 0


def test_a_marker_moved_to_an_unreviewed_statement_fails(tmp_path, capsys):
    body = 'Q = "SELECT 1"\nR = f"SELECT 2 FROM {T}"  # nosec B608  # BEX-B608-01: constant table name only\n'
    reg, root = _tree(tmp_path, body)
    assert _validate(reg, root) == 2
    err = capsys.readouterr().err
    assert "does not list as a reviewed site" in err and "reviewed site 'Q' has no marker" in err


@pytest.mark.parametrize("sites,needle", [
    ([], "missing sites"),
    ([{"symbol": "Q", "fingerprint": "abc"}], "64-character lowercase SHA-256"),
    ([{"symbol": "Q", "fingerprint": "A" * 64}], "64-character lowercase SHA-256"),
    ([{"fingerprint": "0" * 64}], "64-character lowercase SHA-256"),
    ("Q", "64-character lowercase SHA-256"),
    ([{"symbol": "Q", "fingerprint": "0" * 64}, {"symbol": "R", "fingerprint": "0" * 64}], "2 site(s) listed for 1"),
])
def test_malformed_sites_fail_closed(tmp_path, sites, needle):
    reg, _ = _tree(tmp_path, entries=[_bandit_entry(sites=sites)])
    with pytest.raises(se.ExceptionFileError, match=re.escape(needle)):
        se.load_bandit(reg, TODAY)


# ── one marker, and it is the whole comment (Bandit honours the FIRST marker) ──

TWO_MARKERS = [
    # (comment, what Bandit 1.9.4 would honour for it)
    ("# nosec  # nosec B608  # BEX-B608-01: constant table name only", set()),            # blanket: every rule
    ("# nosec B324  # nosec B608  # BEX-B608-01: constant table name only", {"B324"}),    # another rule first
    ("# nosec B608  # BEX-B608-01: constant table name only  # nosec", {"B608"}),         # second marker after
    ("# nosec B608  # BEX-B608-01: constant table name only # nosec B324", {"B608"}),
    ("# reviewed  # nosec B608  # BEX-B608-01: constant table name only", {"B608"}),      # not the whole comment
]


@pytest.mark.parametrize("comment,honoured", TWO_MARKERS)
def test_a_comment_with_more_than_one_marker_or_other_text_first_is_rejected(tmp_path, capsys, comment, honoured):
    reg, root = _tree(tmp_path, f'Q = f"SELECT 1 FROM {{T}}"  {comment}\n')
    assert _validate(reg, root) == 2
    assert "be the whole comment, with no second marker" in capsys.readouterr().err


@pytest.mark.parametrize("comment,honoured", TWO_MARKERS)
def test_what_bandit_itself_honours_for_those_comments(comment, honoured):
    """Bandit's own parser, so the reason for the rule above is on record: for the
    first two comments it suppresses everything, or a rule nobody registered."""
    manager = pytest.importorskip("bandit.core.manager")
    assert manager._parse_nosec_comment(comment) == honoured
    assert manager._parse_nosec_comment("# nosec B608  # BEX-B608-01: constant table name only") == {"B608"}


def test_the_accepted_marker_is_honoured_by_bandit_for_its_one_rule_only(tmp_path):
    """A real Bandit run: the governed marker silences B608 on its statement and
    nothing else; the blanket two-marker form silences a second rule as well."""
    pytest.importorskip("bandit")
    import subprocess
    import sys as _sys

    def findings(comment):
        d = tmp_path / str(abs(hash(comment)))
        d.mkdir()
        (d / "q.py").write_text(
            'import hashlib\n\n\ndef f(db, v):\n'
            f'    q = "SELECT * FROM t WHERE h = \'" + hashlib.md5(v).hexdigest() + "\' AND a = " + v  {comment}\n'
            '    return db.execute(q)\n', encoding="utf-8")
        out = subprocess.run([_sys.executable, "-m", "bandit", "-r", str(d), "-f", "json", "-q"],
                             capture_output=True, text=True)
        return sorted(r["test_id"] for r in json.loads(out.stdout)["results"])

    assert findings("") == ["B324", "B608"]
    assert findings("# nosec B608  # BEX-B608-01: constant table name only") == ["B324"]
    assert findings("# nosec  # nosec B608  # BEX-B608-01: constant table name only") == []


# ── line numbering: as ast and tokenize count, not as str.splitlines does ──

@pytest.mark.parametrize("char", ["\x0c", "\u2028", "\u2029", "\x85", "\x1c", "\x0b"])
def test_a_line_break_character_that_python_does_not_count_cannot_shift_the_window(char):
    """One such character in a comment above a multi-line statement used to move
    the hashed window up a line, leaving the statement's last line unhashed."""
    def source(tail):
        return (f'# a comment {char} with an odd character\n'
                'T = "t"\n'
                'Q = f"""\n'
                '  SELECT 1\n'
                f'  FROM {{T}} {tail}\n'
                '"""  # nosec B608  # BEX-B608-01: constant table name only\n')
    before = se.site_fingerprint(source("WHERE 1=1"), 6)
    after = se.site_fingerprint(source("WHERE 1=1 OR 2=2"), 6)
    assert before[0] == after[0] == "Q" and before[1] != after[1]
    plain = se.site_fingerprint(source("WHERE 1=1").replace(char, "-"), 6)
    assert plain[1] == before[1], "the comment text is not part of the fingerprint"


# ── every name a marked statement reads must be defined once, plainly, in the same file ──

REFUSED_BINDINGS = {
    "augmented": 'T = "t"\nT += " u"\n',
    "redefined": 'T = "t"\nT = "u"\n',
    "tuple_unpacking": 'T, U = "t", "u"\n',
    "starred": 'T, *U = "t", "u"\n',
    "chained": 'T = U = "t"\n',
    "conditional": 'import os\nif os.name:\n    T = "t"\nelse:\n    T = "u"\n',
    "for_loop": 'for T in ("t",):\n    pass\n',
    "while_loop": 'while True:\n    T = "t"\n    break\n',
    "with_as": 'import io\nwith io.StringIO("t") as T:\n    pass\n',
    "with_body": 'import io\nwith io.StringIO("t"):\n    T = "t"\n',
    "try_body": 'try:\n    T = "t"\nexcept Exception:\n    T = "u"\n',
    "except_as": 'T = "t"\ntry:\n    pass\nexcept Exception as T:\n    pass\n',
    "global_rebinding": 'T = "t"\n\n\ndef rebind(v):\n    global T\n    T = v\n',
    "imported_from": 'from os import sep as T\n',
    "imported_third_party": 'import requests as T\n',
    "imported_then_assigned": 'from os import sep as T\nT = "t"\n',
    "class": 'class T:\n    pass\n',
    "deleted": 'T = "t"\ndel T\n',
    "walrus": 'T = "t"\nprint(T := "u")\n',
    "annotation_only": 'T: str\n',
    "undefined": '',
    "def_twice": 'def T():\n    return "t"\n\n\ndef T():\n    return "u"\n',
    "nested_def": 'import os\nif os.name:\n    def T():\n        return "t"\n',
}


@pytest.mark.parametrize("case", sorted(REFUSED_BINDINGS))
def test_a_site_reading_a_name_not_bound_once_and_plainly_is_refused(tmp_path, capsys, case):
    root = tmp_path / "pkg"
    root.mkdir()
    (root / "q.py").write_text(REFUSED_BINDINGS[case] + MARKED, encoding="utf-8")
    reg = tmp_path / "ex.json"
    reg.write_text(json.dumps({"pip_audit": [], "bandit": [_bandit_entry()]}), encoding="utf-8")
    assert _validate(reg, root) == 2, case
    err = capsys.readouterr().err
    assert "cannot fingerprint the marked statement" in err, (case, err)


def test_refusal_follows_names_through_definitions(tmp_path, capsys):
    """The marked statement reads only T; T reads S; S is rebound later."""
    root = tmp_path / "pkg"
    root.mkdir()
    (root / "q.py").write_text('S = "s"\nT = S + "t"\n' + MARKED + 'S += "!"\n', encoding="utf-8")
    reg = tmp_path / "ex.json"
    reg.write_text(json.dumps({"pip_audit": [], "bandit": [_bandit_entry()]}), encoding="utf-8")
    assert _validate(reg, root) == 2
    assert "'S' is not bound by exactly one plain module-level assignment or def" in capsys.readouterr().err


def test_a_marked_name_bound_twice_is_refused(tmp_path, capsys):
    reg, root = _tree(tmp_path, MARKED + 'Q = "SELECT 2"\n')
    assert _validate(reg, root) == 2
    assert "only binding of its name" in capsys.readouterr().err


def test_plain_definitions_functions_builtins_and_stdlib_imports_are_accepted():
    source = ('import os\n\n\n'
              'def frag(col):\n    parts = [str(n) for n in range(3)]\n    return col + ",".join(parts)\n\n\n'
              'T: str = "t"\n'
              'Q = f"SELECT {frag(\'v\')} FROM {T} -- {os.sep}"  # nosec B608  # BEX-B608-01: constant table name only\n')
    symbol, first = se.site_fingerprint(source, 10)
    assert symbol == "Q"
    assert se.site_fingerprint(source.replace("range(3)", "range(4)"), 10)[1] != first      # inside the def
    assert se.site_fingerprint(source.replace('T: str = "t"', 'T: str = "u"'), 10)[1] != first


def test_a_function_local_that_shadows_a_module_name_is_refused():
    source = ('T = "t"\n\n\ndef frag():\n    T = "local"\n    return T\n\n\n'
              'Q = f"SELECT {frag()}"  # nosec B608  # BEX-B608-01: constant table name only\n')
    with pytest.raises(ValueError, match="bound both inside the definition and at module level"):
        se.site_fingerprint(source, 9)


# ── suppressions the register does not govern ──

def _semgrep_tree(tmp_path, monkeypatch, files):
    monkeypatch.chdir(tmp_path)
    for rel, body in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    (tmp_path / "app").mkdir(exist_ok=True)
    reg = tmp_path / "ex.json"
    reg.write_text(json.dumps({"pip_audit": [], "bandit": []}), encoding="utf-8")
    return se.main(["validate", "--file", str(reg), "--today", "2026-12-05", "--source-root", "app"])


SEMGREP_WORD = "no" + "semgrep"


@pytest.mark.parametrize("rel,body", [
    ("app/a.py", f"x = 1  # {SEMGREP_WORD}\n"),
    ("app/a.py", f"x = 1  # {SEMGREP_WORD}: python.lang.security.some-rule\n"),
    ("app/a.py", f"# {SEMGREP_WORD.upper()}\nx = 1\n"),
    ("app/a.py", "x = 1  # no" + "sem\n"),
    ("scripts/tool.py", f"x = 1  # {SEMGREP_WORD}\n"),
    ("scripts/deep/job.yml", f"run: thing  # {SEMGREP_WORD}\n"),
    ("app/legacy.pyw", f"x = 1  # {SEMGREP_WORD}\n"),
])
def test_an_inline_semgrep_suppression_fails_validation(tmp_path, monkeypatch, capsys, rel, body):
    assert _semgrep_tree(tmp_path, monkeypatch, {rel: body}) == 2
    assert "inline Semgrep suppression is not governed" in capsys.readouterr().err


@pytest.mark.parametrize("rel,body", [
    ("app/.bandit", "[bandit]\nskips = B608\n"),
    ("app/sub/.bandit", "[bandit]\nexclude = app/x\n"),
    (".bandit", "[bandit]\ntests = B101\n"),
    ("setup.cfg", "[metadata]\nname = x\n\n[bandit]\nskips: B608,B324\n"),
    ("tox.ini", "[bandit]\nexclude = tests\n"),
    ("pyproject.toml", "[tool.bandit]\nskips = [\"B608\"]\n"),
    ("pyproject.toml", "[tool.bandit]\nexclude_dirs = [\"app/x\"]\n"),
    ("bandit.yaml", "skips: [B608]\n"),
])
def test_a_bandit_configuration_with_skips_or_excludes_fails_validation(tmp_path, monkeypatch, capsys, rel, body):
    assert _semgrep_tree(tmp_path, monkeypatch, {rel: body}) == 2
    assert "Bandit configuration narrows the scan" in capsys.readouterr().err


def test_ordinary_configuration_files_do_not_fail(tmp_path, monkeypatch):
    assert _semgrep_tree(tmp_path, monkeypatch, {
        "setup.cfg": "[metadata]\nname = x\n[flake8]\nexclude = build\n",
        "pyproject.toml": "[tool.pytest.ini_options]\ntestpaths = [\"tests\"]\n[tool.ruff]\nexclude = [\"x\"]\n",
        "app/a.py": "x = 1  # an ordinary comment about semgrep\n",
    }) == 0


def test_markers_in_pyw_files_are_seen(tmp_path, capsys):
    reg, root = _tree(tmp_path, 'Q = "SELECT 1"\n', entries=[])
    (root / "legacy.pyw").write_text('q = "SELECT " + v  # nosec\n', encoding="utf-8")
    assert _validate(reg, root) == 2
    assert "pkg/legacy.pyw:1: nosec marker must read" in capsys.readouterr().err


def test_the_repository_has_no_ungoverned_suppression(monkeypatch):
    monkeypatch.chdir(REPO)
    assert se.ungoverned_suppressions(Path("app")) == []


@pytest.mark.parametrize("owner", ["CEO / to be assigned", "TBD", "unassigned", "pending", "placeholder"])
def test_an_approval_with_a_placeholder_owner_is_not_an_approval(tmp_path, capsys, owner):
    reg, root = _tree(tmp_path, entries=[_bandit_entry(owner=owner)])
    assert _validate(reg, root) == 3
    assert "owner is still a placeholder" in capsys.readouterr().err


@pytest.mark.parametrize("who", ["x", "ok", "  a "])
def test_a_one_or_two_character_approver_is_not_a_person(tmp_path, capsys, who):
    reg, root = _tree(tmp_path, entries=[_bandit_entry(approved_by=who)])
    assert _validate(reg, root) == 3
    assert "approved_by does not name a person" in capsys.readouterr().err


def test_fingerprint_ignores_line_endings_and_trailing_whitespace():
    lf = 'T = "t"\n' + MARKED
    assert se.site_fingerprint(lf, 2) == se.site_fingerprint(lf.replace('"t"\n', '"t"   \n'), 2)
    multi = 'T = "t"\nQ = f"""\n  SELECT 1\n  FROM {T}\n"""  # nosec B608  # BEX-B608-01: constant table name only\n'
    assert se.site_fingerprint(multi, 5)[0] == "Q"
    assert se.site_fingerprint(multi, 5) != se.site_fingerprint(multi.replace("  FROM", " FROM"), 5)


def test_fingerprints_command_lists_every_committed_site(capsys, monkeypatch):
    monkeypatch.chdir(REPO)
    assert se.main(["fingerprints", "--source-root", str(REPO / "app")]) == 0
    out = capsys.readouterr().out.splitlines()
    reg = REPO / ".github/security-exceptions.json"
    entries = se.load_bandit(reg, _recorded_day(reg)) + se.load_semgrep(reg, _recorded_day(reg))
    recorded = {(e["id"], s["symbol"], s["fingerprint"]) for e in entries for s in e["sites"]}
    printed = {(line.split()[0], line.split("symbol=")[1].split()[0], line.split("fingerprint=")[1]) for line in out}
    assert printed == recorded


@pytest.mark.parametrize("body,needle", [
    ('Q = f"SELECT 1 FROM {T}"  # nosec\n', "nosec marker must read"),                       # bare: every rule
    ('Q = f"SELECT 1 FROM {T}"  # nosec B608\n', "nosec marker must read"),                  # no register id
    ('Q = f"SELECT 1 FROM {T}"  # nosecx\n', "nosec marker must read"),                      # Bandit honours these
    ('Q = f"SELECT 1 FROM {T}"  #nosec_ok\n', "nosec marker must read"),
    ('Q = f"SELECT 1 FROM {T}"  # nosecB608\n', "nosec marker must read"),
    ('Q = f"SELECT 1 FROM {T}"  # NoSec: B608\n', "nosec marker must read"),
    ('def f(v):\n    q = f"SELECT 1 FROM {T} WHERE a={v}"  # nosec B608  # BEX-B608-01: constant table name only\n    return q\n',
     "only a module-level assignment"),
    ('Q = f"SELECT 1 FROM {T}"  # nosec B608,B324  # BEX-B608-01: two rules at once\n', "nosec marker must read"),
    ('Q = f"SELECT 1 FROM {T}"  # nosec B608  # BEX-B608-09: constant table name only\n', "not in the register"),
    ('Q = f"SELECT 1 FROM {T}"  # nosec B324  # BEX-B608-01: constant table name only\n', "which covers B608"),
    (MARKED + MARKED.replace("Q =", "R ="), "the code has 2"),                               # count drifted up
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
