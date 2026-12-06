"""The one governed inline Semgrep suppression form (2026-12-06).

`scripts/ci/scanner_exceptions.py validate` accepts an inline Semgrep
suppression only as

    <code>  # SGX-NN: <reason> | <keyword>: <complete.rule.id>

on the last, one-line statement of an undecorated module-level function, with a
matching `semgrep` register entry that is fingerprint-bound to the whole
function and explicitly approved. Everything else still fails. The keyword is
spelled in two parts here so that this file is not itself a suppression.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from scripts.ci import scanner_exceptions as se

REPO = Path(__file__).resolve().parents[1]
KW = "no" + "semgrep"
RULE = "python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1"
MARK = f"# SGX-01: grouping label only | {KW}: {RULE}"
HEAD = 'import hashlib\n\nSEP = "|"\n\n\n'
GOOD = HEAD + f'def key(raw):\n    data = (raw + SEP).encode("utf-8")\n    return hashlib.sha1(data).hexdigest()[:16]  {MARK}\n'
GOOD_LINE = 8


def _entry(source=GOOD, line=GOOD_LINE, **over):
    e = {"id": "SGX-01", "rule": RULE, "path": "app/k.py", "occurrences": 1,
         "sites": [{"symbol": "key", "fingerprint": se.semgrep_site_fingerprint(source, line)[1]}],
         "purpose": "A short grouping label compared for equality only.",
         "justification": "Changing the digest would change every label already produced.",
         "invalidated_by": "Any security use of the label; any change to the function.",
         "compensating_controls": "Checked against the inline marker on every scan run.",
         "owner": "owner-login", "recorded_on": "2026-12-01", "expires": "2027-01-15",
         "approval_status": "approved", "approved_by": "owner-login", "approved_on": "2026-12-02"}
    e.update(over)
    return e


def _run(tmp_path, monkeypatch, files, entries, today="2026-12-05"):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "app").mkdir(exist_ok=True)
    for rel, body in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    reg = tmp_path / "ex.json"
    reg.write_text(json.dumps({"pip_audit": [], "bandit": [], "semgrep": entries}), encoding="utf-8")
    return se.main(["validate", "--file", str(reg), "--today", today, "--source-root", "app"])


# ── the accepted form ──

def test_the_governed_form_with_an_approved_entry_validates(tmp_path, monkeypatch, capsys):
    assert _run(tmp_path, monkeypatch, {"app/k.py": GOOD}, [_entry()]) == 0
    assert "1 valid Semgrep entry covering 1 inline marker(s)" in capsys.readouterr().out


def test_the_governed_form_is_accepted_under_scripts_too(tmp_path, monkeypatch):
    assert _run(tmp_path, monkeypatch, {"scripts/k.py": GOOD}, [_entry(path="scripts/k.py")]) == 0


@pytest.mark.parametrize("over", [
    {"approval_status": "pending owner review", "approved_by": "", "approved_on": ""},
    {"approval_status": "Approved"},
    {"approved_by": "CEO / to be assigned"},
    {"owner": "CEO / to be assigned"},
    {"approved_on": "2026-11-30"},
])
def test_a_recorded_but_unapproved_entry_fails_the_scan(tmp_path, monkeypatch, capsys, over):
    assert _run(tmp_path, monkeypatch, {"app/k.py": GOOD}, [_entry(**over)]) == se.EXIT_NOT_APPROVED == 3
    assert "semgrep entry SGX-01: NOT APPROVED" in capsys.readouterr().err


# ── every other spelling or placement is refused ──

def _fn(last_line, before="    data = raw.encode()\n", head=HEAD, name="key"):
    return head + f"def {name}(raw):\n{before}{last_line}\n"


CALL = "    return hashlib.sha1(data).hexdigest()[:16]"
REFUSED = {
    "bare keyword": _fn(f"{CALL}  # {KW}"),
    "rule only, no register id": _fn(f"{CALL}  # {KW}: {RULE}"),
    "short rule id": _fn(f"{CALL}  # SGX-01: grouping label only | {KW}: insecure-hash-algorithm-sha1"),
    "two-part rule id": _fn(f"{CALL}  # SGX-01: grouping label only | {KW}: x.insecure-hash-algorithm-sha1"),
    "second rule id after the first": _fn(f"{CALL}  {MARK} other.rule.id"),
    "second rule id, comma": _fn(f"{CALL}  {MARK},other.rule.id-x") ,
    "text after the rule id": _fn(f"{CALL}  {MARK}  # and more"),
    "rule id first, register id after": _fn(f"{CALL}  # {KW}: {RULE}  # SGX-01: grouping label only"),
    "short keyword spelling": _fn(f"{CALL}  # SGX-01: grouping label only | {KW[:5]}: {RULE}"),
    "uppercase keyword": _fn(f"{CALL}  # SGX-01: grouping label only | {KW.upper()}: {RULE}"),
    "no reason": _fn(f"{CALL}  # SGX-01: | {KW}: {RULE}"),
    "bandit-style id": _fn(f"{CALL}  # BEX-B324-01: grouping label only | {KW}: {RULE}"),
    "other text before the register id": _fn(f"{CALL}  # ok SGX-01: grouping label only | {KW}: {RULE}"),
    "comment on its own line before the statement": _fn(f"    {MARK}\n{CALL}"),
    "comment on a continuation line": _fn(f"    return (hashlib.sha1(data).hexdigest()[:16]\n            )  {MARK}"),
    "comment on the first line of a two-line statement": _fn(
        f"    return (hashlib.sha1(data).hexdigest()  {MARK}\n            [:16])"),
    "keyword in a string on the same line": _fn(f'    return hashlib.sha1(data).hexdigest() + "{KW}"  {MARK}'),
    "keyword only in a string": _fn(f'    return hashlib.sha1(data).hexdigest() + "{KW}: {RULE}"'),
    "keyword in a docstring": _fn(CALL, before=f'    """{KW}"""\n    data = raw.encode()\n'),
    "not the last statement": _fn("    return x", before=f"    data = raw.encode()\n    x = hashlib.sha1(data).hexdigest()  {MARK}\n"),
    "inside an if": _fn(f"    if raw:\n    {CALL}  {MARK}"),
    "method of a class": HEAD + f"class K:\n    def key(self, data):\n    {CALL}  {MARK}\n",
    "nested function": HEAD + f"def outer():\n    def key(data):\n    {CALL}  {MARK}\n    return key\n",
    "decorated function": HEAD + f"import functools\n\n\n@functools.cache\ndef key(data):\n{CALL}  {MARK}\n",
    "function defined twice": _fn(f"{CALL}  {MARK}") + "\n\ndef key(raw):\n    return raw\n",
    "module-level statement": HEAD + f"K = hashlib.sha1(b'x').hexdigest()  {MARK}\n",
    "lambda at module level": HEAD + f"key = lambda data: hashlib.sha1(data).hexdigest()  {MARK}\n",
    "reads a name bound twice": _fn(f"{CALL}  {MARK}", before="    data = raw.encode() + SEP\n",
                                    head=HEAD + 'SEP = "/"\n\n\n'),
    "reads an imported name": _fn(f"{CALL}  {MARK}", before="    data = helper(raw)\n",
                                  head="import hashlib\nfrom app.other import helper\n\n\n"),
}


@pytest.mark.parametrize("case", sorted(REFUSED))
def test_any_other_spelling_or_placement_is_refused(tmp_path, monkeypatch, capsys, case):
    body = REFUSED[case]
    compile(body, "k.py", "exec")           # every case is valid Python: it is refused, not unparsable
    entry = _entry()
    assert _run(tmp_path, monkeypatch, {"app/k.py": body}, [entry]) == 2, case
    assert "inline Semgrep suppression is not governed" in capsys.readouterr().err


@pytest.mark.parametrize("rel", ["app/k.pyw", "app/conf.yml", "scripts/run.sh", "app/notes.md", "app/q.sql"])
def test_the_governed_form_is_refused_outside_py_files(tmp_path, monkeypatch, capsys, rel):
    assert _run(tmp_path, monkeypatch, {rel: GOOD}, [_entry(path=rel)]) == 2
    captured = capsys.readouterr().err
    assert "inline Semgrep suppression is not governed" in captured or "path must be a .py file" in captured


def test_a_second_governed_marker_in_a_pyw_twin_is_refused(tmp_path, monkeypatch, capsys):
    assert _run(tmp_path, monkeypatch, {"app/k.py": GOOD, "app/k.pyw": GOOD}, [_entry()]) == 2
    assert "app/k.pyw:8: inline Semgrep suppression is not governed" in capsys.readouterr().err


@pytest.mark.parametrize("char", ["\x0c", "\u2028", "\x1c", "\x85"])
def test_a_line_break_character_python_does_not_count_cannot_move_the_marker(tmp_path, monkeypatch, char):
    body = GOOD.replace('SEP = "|"', f'SEP = "|{char}"')
    assert _run(tmp_path, monkeypatch, {"app/k.py": body}, [_entry(body)]) == 0
    assert se.find_semgrep_markers([tmp_path / "app"])[0][0]["line"] == GOOD_LINE


def test_crlf_line_endings_do_not_change_the_result(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "k.py").write_bytes(GOOD.replace("\n", "\r\n").encode("utf-8"))
    found, problems = se.find_semgrep_markers([Path("app")])
    assert problems == [] and found[0]["fingerprint"] == se.semgrep_site_fingerprint(GOOD, GOOD_LINE)[1]


# ── register and code must agree exactly ──

@pytest.mark.parametrize("entries,needle", [
    ([], "Semgrep marker cites SGX-01, which is not in the register"),
    ([_entry(id="SGX-02")], "cites SGX-01, which is not in the register"),
    ([_entry(rule=RULE.replace("sha1", "md5"))], f"Semgrep marker {RULE} cites SGX-01, which covers"),
    ([_entry(path="app/other.py")], "cites SGX-01, which covers app/other.py"),
    ([_entry(sites=[{"symbol": "other", "fingerprint": "0" * 64}])], "marks 'key', which the register does not list"),
    ([_entry(sites=[{"symbol": "key", "fingerprint": "0" * 64}])], "'key' CHANGED since it was reviewed"),
    ([_entry(), _entry(id="SGX-02")], "semgrep entry SGX-02: register records 1 marker(s)"),
])
def test_marker_and_register_drift_fails_closed(tmp_path, monkeypatch, capsys, entries, needle):
    assert _run(tmp_path, monkeypatch, {"app/k.py": GOOD}, entries) == 2
    assert needle in capsys.readouterr().err


def test_an_entry_whose_marker_was_removed_fails(tmp_path, monkeypatch, capsys):
    body = GOOD.replace("  " + MARK, "")
    assert _run(tmp_path, monkeypatch, {"app/k.py": body}, [_entry()]) == 2
    assert "semgrep entry SGX-01: register records 1 marker(s) in app/k.py, the code has 0" in capsys.readouterr().err


@pytest.mark.parametrize("old,new", [
    ("hexdigest()[:16]", "hexdigest()[:12]"),                       # the marked statement
    ('(raw + SEP).encode("utf-8")', '(raw + SEP + SEP).encode("utf-8")'),   # an earlier line of the function
    ("def key(raw):", "def key(raw, salt=None):"),                  # the signature
    ('SEP = "|"', 'SEP = "/"'),                                     # a module constant it reads
    ("hashlib.sha1(data)", "hashlib.sha1(data, usedforsecurity=True)"),
])
def test_any_change_to_the_function_or_what_it_reads_fails_until_re_reviewed(tmp_path, monkeypatch, capsys, old, new):
    assert old in GOOD
    assert _run(tmp_path, monkeypatch, {"app/k.py": GOOD.replace(old, new)}, [_entry()]) == 2
    assert "'key' CHANGED since it was reviewed" in capsys.readouterr().err


def test_comments_and_blank_lines_do_not_change_the_fingerprint(tmp_path, monkeypatch):
    body = GOOD.replace("def key(raw):\n", "def key(raw):\n    # why this is a label\n\n").replace("\n\n\n", "\n\n\n\n", 1)
    assert _run(tmp_path, monkeypatch, {"app/k.py": body}, [_entry()]) == 0


def test_a_marker_moved_to_another_function_fails(tmp_path, monkeypatch, capsys):
    body = GOOD.replace("  " + MARK, "") + f"\n\ndef other(data):\n    return hashlib.sha1(data).hexdigest()  {MARK}\n"
    assert _run(tmp_path, monkeypatch, {"app/k.py": body}, [_entry()]) == 2
    assert "marks 'other', which the register does not list" in capsys.readouterr().err


# ── the entry itself ──

@pytest.mark.parametrize("field", se.SEMGREP_REQUIRED)
def test_every_semgrep_governance_field_is_required(tmp_path, monkeypatch, capsys, field):
    entry = _entry()
    del entry[field]
    assert _run(tmp_path, monkeypatch, {"app/k.py": GOOD}, [entry]) == 2
    assert field in capsys.readouterr().err


@pytest.mark.parametrize("over,needle", [
    ({"id": "SGX-1"}, "is not of the form SGX-01"),
    ({"id": "BEX-B324-01"}, "is not of the form SGX-01"),
    ({"rule": "insecure-hash-algorithm-sha1"}, "is not a complete dotted Semgrep rule id"),
    ({"rule": "python.lang.*"}, "is not a complete dotted Semgrep rule id"),
    ({"purpose": "label"}, "purpose shorter than"),
    ({"invalidated_by": "n/a"}, "invalidated_by shorter than"),
    ({"expires": "2027-06-01"}, "exceeds 90"),
    ({"recorded_on": "2026-12-25"}, "recorded_on is in the future"),
    ({"occurrences": 0}, "occurrences"),
    ({"sites": [{"symbol": "key", "fingerprint": "abc"}]}, "64-character lowercase SHA-256"),
])
def test_bad_semgrep_entries_fail_closed(tmp_path, monkeypatch, capsys, over, needle):
    assert _run(tmp_path, monkeypatch, {"app/k.py": GOOD}, [_entry(**over)]) == 2
    assert needle in capsys.readouterr().err


def test_an_expired_semgrep_entry_turns_validate_red(tmp_path, monkeypatch, capsys):
    assert _run(tmp_path, monkeypatch, {"app/k.py": GOOD}, [_entry()], today="2027-01-16") == 2
    assert "EXPIRED" in capsys.readouterr().err


def test_a_semgrep_key_that_is_not_a_list_fails(tmp_path, monkeypatch, capsys):
    assert _run(tmp_path, monkeypatch, {"app/k.py": "x = 1\n"}, {"SGX-01": {}}) == 2
    assert "top-level key 'semgrep' must be a list" in capsys.readouterr().err


# ── the committed entry ──

def _committed():
    reg = REPO / ".github/security-exceptions.json"
    return reg, json.loads(reg.read_text(encoding="utf-8"))["semgrep"]


def test_the_committed_register_has_exactly_one_semgrep_entry_for_one_statement(monkeypatch):
    monkeypatch.chdir(REPO)
    reg, raw = _committed()
    assert [(e["id"], e["rule"], e["path"], e["occurrences"]) for e in raw] == [
        ("SGX-01", RULE, "app/Tefca/sam_screening.py", 1)]
    found, problems = se.find_semgrep_markers()
    assert problems == []
    assert [(s["id"], s["rule"], s["path"], s["symbol"]) for s in found] == [
        ("SGX-01", RULE, "app/Tefca/sam_screening.py", "_stable_key")]
    assert found[0]["fingerprint"] == raw[0]["sites"][0]["fingerprint"]
    line = (REPO / "app/Tefca/sam_screening.py").read_text(encoding="utf-8").split("\n")[found[0]["line"] - 1]
    assert "hashlib.sha1(" in line and "usedforsecurity=False" in line


def test_the_committed_semgrep_entry_is_not_approved_by_this_change():
    """The entry is prepared for review. Nothing in the repository approves it;
    when a named person does, this test is updated in that same reviewed change."""
    _, raw = _committed()
    assert raw[0]["approval_status"] == "pending owner review"
    assert raw[0]["approved_by"] == "" and raw[0]["approved_on"] == ""


def test_the_grouping_digest_is_identical_with_and_without_the_usedforsecurity_flag():
    from app.Tefca import sam_screening as ss
    member = {"classification": "Individual", "name": "", "last": "Doe", "first": "Jane", "state": "md", "zip": "20850-1234"}
    raw = "|".join(["Individual", "", "doe", "jane", "MD", "20850"]).encode("utf-8")
    plain = getattr(hashlib, "sha" + "1")(raw).hexdigest()
    flagged = getattr(hashlib, "sha" + "1")(raw, usedforsecurity=False).hexdigest()
    assert plain == flagged
    assert ss._stable_key("name_location", [member]) == "name_location:" + plain[:16]


# ── blind spots closed 2026-12-06: any file kind, and scanner ignore files ──

@pytest.mark.parametrize("rel", ["app/static/site.css", "app/Makefile", "scripts/run", "app/data.bin.txt",
                                 "app/templates/page.jinja2", "scripts/tool.ps1", "app/x.PY"])
def test_a_suppression_in_any_file_kind_fails(tmp_path, monkeypatch, capsys, rel):
    assert _run(tmp_path, monkeypatch, {rel: f"value  /* {KW} */\n"}, []) == 2
    assert f"{rel}:1: inline Semgrep suppression is not governed" in capsys.readouterr().err


def test_a_suppression_in_a_file_that_is_not_utf8_fails(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "blob").write_bytes(b"\xff\xfe " + KW.encode() + b"\n")
    reg = tmp_path / "ex.json"
    reg.write_text(json.dumps({"pip_audit": [], "bandit": []}), encoding="utf-8")
    assert se.main(["validate", "--file", str(reg), "--today", "2026-12-05", "--source-root", "app"]) == 2
    assert "app/blob: inline Semgrep suppression is not governed" in capsys.readouterr().err


def test_files_without_the_keyword_are_not_a_problem_whatever_their_kind(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "logo.png").write_bytes(bytes(range(256)) * 4)
    assert _run(tmp_path, monkeypatch, {"app/site.css": "a { color: red }\n", "app/Makefile": "all:\n"}, []) == 0


@pytest.mark.parametrize("rel", [
    ".semgrepignore".replace("semgrep", "sem" + "grep"), "app/." + "sem" + "grepignore", "scripts/deep/." + "sem" + "grepignore",
    ".gitleaksignore", "tests/.gitleaksignore", ".gitleaks.toml", "gitleaks.toml", "config/gitleaks.yaml",
    ".gitleaks-baseline.json", "bandit-baseline.json", ".bandit_baseline", "sem" + "grep-baseline.json",
    "gitleaks-allowlist.toml", ".trivyignore", ".snyk", "pip-audit-ignore.txt",
])
def test_a_scanner_ignore_baseline_or_allowlist_file_fails(tmp_path, monkeypatch, capsys, rel):
    assert _run(tmp_path, monkeypatch, {rel: "anything\n"}, []) == 2
    assert f"{rel}: scanner ignore / baseline / allowlist file is not registered" in capsys.readouterr().err


def test_ordinary_files_with_similar_names_do_not_fail(tmp_path, monkeypatch):
    files = {name: "x\n" for name in (".gitignore", ".dockerignore", "docs/PERFORMANCE_BASELINE.md",
                                      "scripts/phase9_baseline.py", "docs/gitleaks.md",
                                      "node_modules/pkg/.gitleaksignore", ".git/info/.gitleaksignore")}
    assert _run(tmp_path, monkeypatch, files, []) == 0


def test_the_repository_has_no_scanner_ignore_file():
    assert se.scanner_ignore_files(REPO) == []
