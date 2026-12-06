"""Composed SQL statements: recorded, fingerprinted and text-pinned (2026-12-06).

Bandit reports SQL text built with an f-string, `+`, `%` or `.format`. It does
not report `"".join((a, b))` or `A_SQL.replace(x, y)`. Statements spelled that way are therefore not
"remediated" and are not exceptions either: `.github/security-exceptions.json`
lists every one under `composed_statements`, `scanner_exceptions.py validate`
fails when the code and that list differ, and this file pins what each one
evaluates to (which also covers a fragment imported from another module).

To regenerate the fixture after a REVIEWED change:
    python tests/test_composed_sql_text_pins_2026_12_06.py --write
"""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
FIXTURE_PATH = Path(__file__).parent / "fixtures" / "composed_sql_text_2026_12_06.json"
REGISTER = json.loads((REPO / ".github/security-exceptions.json").read_text(encoding="utf-8"))
RECORDED = sorted(f"{e['path']}:{e['symbol']}" for e in REGISTER["composed_statements"])


def _plain(value):
    """A JSON-able copy: mapping keys become their repr, tuples become lists."""
    if isinstance(value, dict):
        return {repr(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_plain(v) for v in value]
    assert isinstance(value, (str, bool, int, type(None))), type(value)
    return value


def _evaluated(key: str):
    path, symbol = key.split(":")
    module = importlib.import_module(path[:-3].replace("/", "."))
    return _plain(getattr(module, symbol))


def _strings(value):
    if isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)
    elif isinstance(value, str):
        yield value


def test_the_register_lists_exactly_the_composed_statements_in_the_code(monkeypatch):
    from scripts.ci import scanner_exceptions as se

    monkeypatch.chdir(REPO)
    found, problems = se.find_composed_statements(se.semgrep_roots(Path("app")))
    assert problems == []
    assert sorted(f"{s['path']}:{s['symbol']}" for s in found) == RECORDED
    se.check_composed_statements(se.load_composed(REPO / ".github/security-exceptions.json"),
                                 se.semgrep_roots(Path("app")))


def test_every_recorded_statement_has_a_text_pin_and_nothing_else_does():
    assert sorted(json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))) == RECORDED


@pytest.mark.parametrize("key", RECORDED)
def test_composed_statement_text_is_unchanged(key):
    assert _evaluated(key) == json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))[key]


@pytest.mark.parametrize("key", RECORDED)
def test_composed_statement_is_fixed_text_with_only_bound_parameters(key):
    texts = [t for t in _strings(_evaluated(key)) if " " in t]
    assert texts
    for text_ in texts:
        assert "{" not in text_ and "%s" not in text_ and "%(" not in text_


SAMPLE = '''import os

_PART = "FROM t WHERE a = :a"
_Q_SQL = "".join(("SELECT 1 ", _PART))
'''


def _sites(source):
    from scripts.ci import scanner_exceptions as se
    return se.composed_sites(source)


def test_a_composed_constant_is_found_and_follows_what_it_reads():
    sites, problems = _sites(SAMPLE)
    assert problems == [] and list(sites) == ["_Q_SQL"]
    assert _sites(SAMPLE.replace("a = :a", "a = :a OR 1=1"))[0]["_Q_SQL"] != sites["_Q_SQL"]
    assert _sites(SAMPLE.replace("SELECT 1 ", "SELECT 2 "))[0]["_Q_SQL"] != sites["_Q_SQL"]
    assert _sites(SAMPLE.replace("import os\n", "import os\n# note\n"))[0] == sites


@pytest.mark.parametrize("source,needle", [
    ('def f(v):\n    return "".join(("SELECT 1 FROM t WHERE a = ", v))\n\n\ndef g(v):\n    return f(v)\n',
     "used outside a module-level constant"),
    ('def f(v):\n    q = "".join(("SELECT 1 FROM t WHERE a = ", v))\n    return q\n', "nothing uses it"),
    ('class K:\n    Q = "".join(("SELECT 1 ", "FROM t"))\n', "joined outside a module-level constant"),
    ('def outer():\n    def f(v):\n        return "".join(("SELECT 1 FROM t WHERE a = ", v))\n    return f\n',
     "joined outside a module-level constant"),
    ('Q = lambda v: "".join(("SELECT 1 FROM t WHERE a = ", v))\n', "joined outside a module-level constant"),
    ('import os\nP = os.environ["P"]\nP = P + "x"\nQ_SQL = "".join(("SELECT 1 FROM ", P))\n',
     "cannot fingerprint composed statement 'Q_SQL'"),
    ('Q_SQL = "".join(("SELECT 1 FROM ", undefined_name))\n', "is not defined in this file"),
    ('Q_SQL = "".join(("SELECT 1 ", "FROM t"))\nQ_SQL = Q_SQL + " x"\n', "joined outside a module-level constant"),
])
def test_composition_that_is_not_fixed_at_import_is_a_problem(source, needle):
    compile(source, "m.py", "exec")
    sites, problems = _sites(source)
    assert any(needle in p for p in problems), problems


def _validate(tmp_path, monkeypatch, body, composed):
    from scripts.ci import scanner_exceptions as se

    monkeypatch.chdir(tmp_path)
    (tmp_path / "app").mkdir(exist_ok=True)
    (tmp_path / "app" / "m.py").write_text(body, encoding="utf-8")
    reg = tmp_path / "ex.json"
    reg.write_text(json.dumps({"pip_audit": [], "bandit": [], "composed_statements": composed}), encoding="utf-8")
    return se.main(["validate", "--file", str(reg), "--today", "2026-12-06", "--source-root", "app"])


def test_validate_fails_closed_on_new_changed_or_missing_composed_statements(tmp_path, monkeypatch, capsys):
    good = [{"path": "app/m.py", "symbol": "_Q_SQL", "fingerprint": _sites(SAMPLE)[0]["_Q_SQL"]}]
    assert _validate(tmp_path, monkeypatch, SAMPLE, good) == 0
    capsys.readouterr()
    assert _validate(tmp_path, monkeypatch, SAMPLE, []) == 2
    assert "'_Q_SQL' is not in the register's composed_statements list" in capsys.readouterr().err
    assert _validate(tmp_path, monkeypatch, SAMPLE.replace("a = :a", "a = :a OR 1=1"), good) == 2
    assert "'_Q_SQL' CHANGED since it was recorded" in capsys.readouterr().err
    assert _validate(tmp_path, monkeypatch, "x = 1\n", good) == 2
    assert "which the code no longer has" in capsys.readouterr().err
    assert _validate(tmp_path, monkeypatch, SAMPLE, [{"path": "app/m.py", "symbol": "_Q_SQL", "fingerprint": "x"}]) == 2
    assert "64-character lowercase SHA-256" in capsys.readouterr().err
    assert _validate(tmp_path, monkeypatch, 'def f(v):\n    return "".join(("SELECT 1 FROM t WHERE a = ", v))\n\n\n'
                     'def g(v):\n    return f(v)\n', []) == 2
    assert "used outside a module-level constant" in capsys.readouterr().err


def test_a_constant_derived_with_replace_is_found_and_other_replace_calls_are_not():
    source = ('_A_SQL = "SELECT 1 FROM t /*X*/"\n_B_SQL = _A_SQL.replace("/*X*/", "WHERE a = :a")\n\n\n'
              'def f(query):\n    return query.replace(";", "&")\n')
    sites, problems = _sites(source)
    assert problems == [] and list(sites) == ["_B_SQL"]
    assert _sites(source.replace("a = :a", "a = :b"))[0]["_B_SQL"] != sites["_B_SQL"]
    assert _sites(source.replace("FROM t", "FROM u"))[0]["_B_SQL"] != sites["_B_SQL"]
    _, problems = _sites('_A_SQL = "SELECT 1 FROM t /*X*/"\n\n\ndef f(v):\n    return _A_SQL.replace("/*X*/", v)\n')
    assert any("joined outside a module-level constant" in p or "nothing uses it" in p for p in problems)


def test_a_join_with_a_named_separator_is_found():
    source = '_SEP = " "\n_Q_SQL = _SEP.join(("SELECT 1", "FROM t"))'
    sites, problems = _sites(source + "\n")
    assert problems == [] and list(sites) == ["_Q_SQL"]
    assert _sites(source.replace('" "', '" /*x*/ "') + "\n")[0]["_Q_SQL"] != sites["_Q_SQL"]


@pytest.mark.parametrize("source", [
    'import re\n_a_sql = "SELECT 1 FROM t /*X*/"\n_b = re.sub("/[*]X[*]/", "WHERE a = :a", _a_sql)\n',
    '_a = "SELECT 1 FROM t /*X*/"\n_b = _a.replace("/*X*/", "WHERE a = :a")\n',
    '_A_SQL = "SELECT {c} FROM t"\n\n\ndef f(c):\n    return _A_SQL.format(c=c)\n',
    'def f(parts):\n    return " ".join(parts)\n',
])
def test_known_limit_these_spellings_are_not_detected(source):
    """The composed list is NOT exhaustive. These compositions pass unseen by
    Bandit and by the validator; this test records the limit so that nobody
    reads the list as proof that no other composed SQL exists."""
    compile(source, "m.py", "exec")
    assert _sites(source) == ({}, [])


def test_the_register_and_the_validator_say_the_list_is_not_exhaustive(capsys):
    from scripts.ci import scanner_exceptions as se

    assert "not exhaustive" in REGISTER["_readme"]
    assert "NOT EXHAUSTIVE" in se.__doc__
    se.main(["validate", "--file", str(REPO / ".github/security-exceptions.json"), "--today", "2026-12-06",
             "--source-root", str(REPO / "app")])
    assert "This list is NOT exhaustive" in capsys.readouterr().out


if __name__ == "__main__" and sys.argv[1:] == ["--write"]:
    sys.path.insert(0, str(REPO))
    FIXTURE_PATH.write_text(json.dumps({key: _evaluated(key) for key in RECORDED}, indent=1, sort_keys=True) + "\n",
                            encoding="utf-8")
    print(f"wrote {len(RECORDED)} pins to {FIXTURE_PATH}")
