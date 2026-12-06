"""SQL text pins for the 2026-12-06 statement restructuring.

Statements that used to be assembled inside functions (f-strings, `+`) are now
import-time constants or closed mappings of prebuilt statements.
`tests/fixtures/sql_text_before_2026_12_06.json` holds the exact text every one
of them produced BEFORE that change, captured by evaluating the original
expressions on the unmodified tree. The tests below run the real functions
against a recording fake session and compare text with text, so a failure shows
a diff. They also pin WHICH statement each function picks and the exact set of
bound-parameter names it sends. No database.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import itertools
import json
import textwrap
from pathlib import Path

import pytest

BEFORE = json.loads((Path(__file__).parent / "fixtures" / "sql_text_before_2026_12_06.json")
                    .read_text(encoding="utf-8"))
USED = set()


def before(key: str) -> str:
    USED.add(key)
    return BEFORE[key]


class _Result:
    def __init__(self, first=None):
        self._first = first

    def scalar(self):
        return 0

    def all(self):
        return []

    def fetchall(self):
        return []

    def one(self):
        return (0, 0, 0, 0, 0)

    def first(self):
        return self._first

    def mappings(self):
        return self

    def __iter__(self):
        return iter(())


class _Db:
    """Records the text and the bound-parameter names of every statement executed."""

    def __init__(self, first=None):
        self.seen, self._first = [], first

    async def execute(self, stmt, params=None):
        self.seen.append((str(stmt), set(params or {})))
        return _Result(self._first)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _run(coro):
    return asyncio.run(coro)


# ── closed mappings: every combination, through the function that executes it ──

QA_FILTERS = (("review_id", "rid", "r-1"), ("gate_name", "gn", "g"), ("gate_type", "gt", "t"), ("passed", "p", False))


@pytest.mark.parametrize("mask", range(16))
def test_qa_audit_trail_executes_the_original_statement_for_every_filter_combination(mask):
    from app.Tefca import routes

    kwargs = {"review_id": None, "gate_name": None, "gate_type": None, "passed": None}
    expected_params = {"lim"}
    for bit, (arg, bind, value) in enumerate(QA_FILTERS):
        if mask & (1 << bit):
            kwargs[arg] = value                 # passed=False must still filter
            expected_params.add(bind)
    db = _Db()
    _run(routes.qa_audit_trail(limit=100, db=db, user=None, **kwargs))
    assert db.seen == [(before(f"routes_qa_audit:mask={mask}"), expected_params)]


def test_qa_audit_trail_empty_strings_do_not_filter_and_limit_is_clamped():
    from app.Tefca import routes

    db = _Db()
    _run(routes.qa_audit_trail(review_id="", gate_name="", gate_type="", passed=None, limit=10**6, db=db, user=None))
    assert db.seen == [(before("routes_qa_audit:mask=0"), {"lim"})]
    assert len(routes._QA_AUDIT_SQL) == 16


@pytest.mark.parametrize("start,end", list(itertools.product((None, "2026-01-01"), repeat=2)))
def test_connector_trend_executes_the_original_statement(start, end):
    from app.Tefca import reporting

    db = _Db()
    _run(reporting._chart_connector_health_trend(db, start, end))
    key = f"reporting:399:start={start is not None}:end={end is not None}"
    expected = ({"start"} if start else set()) | ({"end"} if end else set())
    assert db.seen == [(before(key), expected)]
    assert len(reporting._CONNECTOR_HEALTH_SQL) == 4


@pytest.mark.parametrize("agency", [None, "", "fcc"])
def test_cost_summary_executes_the_original_three_statements(agency, monkeypatch):
    from app.bulletin_intelligence import bulletin_store

    db = _Db(first={"runs": 0, "cost": 0, "tin": 0, "tout": 0, "calls": 0})
    monkeypatch.setattr(bulletin_store, "_enabled", True)
    monkeypatch.setattr(bulletin_store, "async_session_maker", lambda: db)
    _run(bulletin_store.fetch_cost_summary(agency_id=agency, days=7))
    flag = bool(agency)
    params = {"since", "agency_id"} if flag else {"since"}
    assert db.seen == [(before(f"bulletin_store:{line}:agency={flag}"), params) for line in (512, 518, 524)]
    assert set(bulletin_store._COST_SUMMARY_SQL) == {False, True}


@pytest.mark.parametrize("enabled_only,key", [(False, "source_registry:all"), (True, "source_registry:enabled")])
def test_fetch_sources_executes_the_original_statement(enabled_only, key, monkeypatch):
    from app.bulletin_intelligence import bulletin_store, source_registry

    db = _Db()
    monkeypatch.setattr(bulletin_store, "_enabled", True, raising=False)
    monkeypatch.setattr(bulletin_store, "async_session_maker", lambda: db)
    _run(source_registry.fetch_sources(enabled_only=enabled_only, limit=5))
    assert db.seen == [(before(key), {"lim"})]


@pytest.mark.parametrize("store_exists", [False, True])
def test_sam_candidates_executes_the_original_statement_for_both_store_states(store_exists, monkeypatch):
    from app.tefca_registry.rce import sam_extract_enumeration as sx
    from app.tefca_registry.rce import verification_findings as vf

    async def exists(_db):
        return store_exists
    monkeypatch.setattr(vf, "_name_only_store_exists", exists)
    db = _Db()
    _run(sx.list_candidates(db, "00000000-0000-0000-0000-000000000001"))
    assert db.seen == [
        (before("sam_extract:_CANDIDATES_COUNT_SQL"), {"i", "src"}),
        (before(f"sam_extract:candidates:name_only_store={store_exists}"), {"i", "src", "limit", "offset"})]
    assert sx._CANDIDATES_SQL.count("/*NAME_ONLY_EXCLUSION*/") == 1
    assert all("NAME_ONLY_EXCLUSION" not in s for s in sx._CANDIDATES_SQL_BY_NAME_ONLY_STORE.values())
    assert before("sam_extract:_CANDIDATES_SQL") == sx._CANDIDATES_SQL


def test_sam_summary_and_edition_statements_are_unchanged():
    from app.tefca_registry.rce import sam_extract_enumeration as sx

    assert sx._SUMMARY_SQL == before("sam_extract:_SUMMARY_SQL")
    assert sx._EDITIONS_SQL == before("sam_extract:_EDITIONS_SQL")


def test_drilldown_executes_the_original_statements_for_every_sort_key():
    from app.reports.data import verification_drilldown as vd

    source = sorted(vd.SOURCES)[0]
    outcome = next(o for o in vd.OUTCOMES if o != "failed")
    base = {"i", "source", "outcome"}
    for sort in sorted(vd._SORT_COLUMNS):
        db = _Db()
        result = _run(vd.list_outcome_entities(db, "x", source=source, outcome=outcome, sort=sort))
        assert db.seen == [(before("drilldown:list:count"), base),
                           (before(f"drilldown:list:page:{sort}"), base | {"limit", "offset"})]
        assert result["sort"] == vd._SORT_COLUMNS[sort]

        db = _Db()
        _run(vd.outcome_entities_csv_rows(db, "x", source=source, outcome=outcome, sort=sort))
        assert db.seen == [(before(f"drilldown:csv_all:{sort}"), base)]

        async def _iterate():
            d = _Db()
            async for _ in vd.iter_outcome_entities_csv_rows(d, "x", source=source, outcome=outcome, sort=sort):
                pass
            return d

        assert _run(_iterate()).seen == [(before(f"drilldown:csv_iter:{sort}"), base | {"limit", "offset"})]

    db = _Db()
    _run(vd.count_outcome_entities(db, "x", source=source, outcome=outcome))
    assert db.seen == [(before("drilldown:count"), base)]
    assert set(vd._STATEMENTS_BY_SORT) == set(vd._SORT_COLUMNS) == {"line_number", "entity_name", "npi"}


@pytest.mark.parametrize("hostile", ["npi; DROP TABLE x", "entity_name desc", "", "LINE_NUMBER", "1"])
def test_drilldown_unknown_sort_key_selects_the_default_statement(hostile):
    from app.reports.data import verification_drilldown as vd

    source = sorted(vd.SOURCES)[0]
    outcome = next(o for o in vd.OUTCOMES if o != "failed")
    db = _Db()
    result = _run(vd.list_outcome_entities(db, "x", source=source, outcome=outcome, sort=hostile))
    assert db.seen[1][0] == before(f"drilldown:list:page:{vd.DEFAULT_SORT}")
    assert result["sort"] == vd._SORT_COLUMNS[vd.DEFAULT_SORT]


# ── import-time constants, through the functions that execute them ──

def test_verification_coverage_readers_execute_the_original_statements():
    from app.tefca_registry.rce import verification_coverage as vc

    for func, key in ((vc._eligible_count, "verification_coverage:148"),
                      (vc._verification_rows, "verification_coverage:154"),
                      (vc._dimension_rows, "verification_coverage:166")):
        db = _Db()
        _run(func(db, "00000000-0000-0000-0000-000000000001"))
        assert db.seen == [(before(key), {"i"})]


def test_disposition_listing_executes_the_original_count_and_page_statements():
    from app.tefca_registry.rce import exception_ledger as el

    db = _Db()
    _run(el.list_dispositions(db, "00000000-0000-0000-0000-000000000001", enrich=False))
    filters = {"i", "disp", "row", "name", "npi", "sev", "res", "rule", "finding_filter"}
    assert db.seen[-2:] == [(before("exception_ledger:859"), filters),
                            (before("exception_ledger:861"), filters | {"lim", "off"})]
    assert el._FINDINGS_FOR_RECORDS_SQL == before("exception_ledger:716")
    assert "text(_FINDINGS_FOR_RECORDS_SQL)" in inspect.getsource(el._enrich_dispositions)


def test_reconciliation_review_statements_are_unchanged_and_still_executed():
    from app.tefca_registry.rce import reconciliation as rec

    assert rec._DEFAULT_ROUTED_UNADJUDICATED_SQL == before("reconciliation:99")
    assert rec._REVIEWS_WITHOUT_EVIDENCE_SQL == before("reconciliation:327")
    assert rec._REVIEWS_WITHOUT_RULE_SQL == before("reconciliation:340")
    assert "text(_DEFAULT_ROUTED_UNADJUDICATED_SQL)" in inspect.getsource(rec.default_routed_unadjudicated)
    gate = inspect.getsource(rec.reconcile_delivery)
    assert "text(_REVIEWS_WITHOUT_EVIDENCE_SQL)" in gate and "text(_REVIEWS_WITHOUT_RULE_SQL)" in gate
    compiled = rec.text(rec._DEFAULT_ROUTED_UNADJUDICATED_SQL).compile()
    assert set(compiled.params) == {"i", "dc", "det", "sup"}


# ── statements whose identifier is now written into a literal ──

def _literal_statements(func):
    """Every SQL string literal passed to text()/_scalar() inside `func`."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(func)))
    return [node.args[0].value for node in ast.walk(tree)
            if isinstance(node, ast.Call) and node.args
            and getattr(node.func, "id", getattr(node.func, "attr", "")) in ("text", "_scalar")
            and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)]


def test_inlined_identifier_statements_are_byte_identical_literals():
    from app.reports.data.arc_population_report import ArcPopulationReport as A
    from app.tefca_registry.rce import delivery_jobs, disposition_followups, dispositions
    from app.tefca_registry.rce import exception_ledger, iqvia_flg07, reconciliation

    for func, key in [
        (A.denominator, "arc_population_report:84"),
        (A.address_comparison, "arc_population_report:109"),
        (A.address_comparison, "arc_population_report:120"),
        (A.address_comparison, "arc_population_report:123"),
        (A.address_comparison, "arc_population_report:126"),
        (A.exceptions, "arc_population_report:157"),
        (A.applicability, "arc_population_report:171"),
        (delivery_jobs._records_without_disposition_by_intake, "delivery_jobs:912"),
        (disposition_followups.summary, "disposition_followups:524"),
        (dispositions.current_for_intake, "dispositions:87"),
        (dispositions.counts_for_intake, "dispositions:104"),
        (dispositions.records_without_disposition, "dispositions:126"),
        (exception_ledger._record_level_counts, "exception_ledger:615"),
        (iqvia_flg07.store_state, "iqvia_flg07:177"),
        (iqvia_flg07.run_totals, "iqvia_flg07:259"),
        (reconciliation.reconcile_delivery, "reconciliation:160"),
    ]:
        assert before(key) in _literal_statements(func), f"{func.__qualname__}: {key} is not a literal in this function"


def test_written_out_identifiers_are_the_names_the_models_use():
    """A name written into a literal must be the table or view the ORM maps."""
    from app.Tefca.models import TEFCADimensionEvidence
    from app.tefca_registry.rce import disposition_followup_models as fm
    from app.tefca_registry.rce import iqvia_flg07
    from app.tefca_registry.rce import traceability_models as tm
    from app.tefca_registry.rce import verification_coverage as vc

    assert TEFCADimensionEvidence.__tablename__ == "tefca_dimension_evidence"
    assert iqvia_flg07.IqviaFlg07RecordOutcome.__tablename__ == iqvia_flg07.TABLE == "iqvia_flg07_record_outcome"
    assert fm.TABLE == "rce_disposition_followups"
    assert tm.CURRENT_DISPOSITIONS_VIEW == "rce_current_dispositions"
    assert f"('{vc._DISABLED_FAILURE_CLASS}', '{vc._STOPPED_FAILURE_CLASS}'))" in vc._DISABLED_ROW_SQL


# ── structure: no statement is built in place any more ──

#: module -> number of text() calls whose argument is still built in place
#: (f-string, `+`, `%`, `.format`). These are pre-existing and not part of this
#: change; the number may only go DOWN.
BUILT_IN_PLACE_ALLOWED = {
    "app/Tefca/reporting.py": 0,
    "app/bulletin_intelligence/bulletin_store.py": 0,
    "app/bulletin_intelligence/source_registry.py": 0,
    "app/reports/data/arc_population_report.py": 0,
    "app/reports/data/verification_drilldown.py": 0,
    "app/tefca_registry/rce/dispositions.py": 0,
    "app/tefca_registry/rce/exception_ledger.py": 0,
    "app/tefca_registry/rce/reconciliation.py": 0,
    "app/tefca_registry/rce/sam_extract_enumeration.py": 0,
    "app/tefca_registry/rce/verification_coverage.py": 0,
    "app/tefca_registry/rce/delivery_jobs.py": 0,
    "app/tefca_registry/rce/disposition_followups.py": 1,   # store_exists: to_regclass on the constant table name
    "app/tefca_registry/rce/iqvia_flg07.py": 1,             # a column server_default, not a query
}


#: Already on the base commit and not touched by this change: a module template
#: `.format`-ed with two module constants (no request value). Listed, not hidden;
#: a whole-tree Semgrep run still reports it.
ASSEMBLED_IN_FUNCTION_BEFORE_THIS_CHANGE = {
    ("app/tefca_registry/rce/verification_coverage.py", "list_not_attempted"),
}


def _built_in_place(tree) -> int:
    def dynamic(node) -> bool:
        if isinstance(node, (ast.JoinedStr, ast.BinOp)):
            return True
        return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("format", "join", "replace"))
    return sum(1 for n in ast.walk(tree)
               if isinstance(n, ast.Call) and n.args
               and getattr(n.func, "id", getattr(n.func, "attr", "")) == "text" and dynamic(n.args[0]))


@pytest.mark.parametrize("rel", sorted(BUILT_IN_PLACE_ALLOWED))
def test_no_statement_is_built_in_place_in_the_restructured_modules(rel):
    repo = Path(__file__).resolve().parents[1]
    tree = ast.parse((repo / rel).read_text(encoding="utf-8"))
    assert _built_in_place(tree) <= BUILT_IN_PLACE_ALLOWED[rel]
    # and nothing inside a function assigns SQL by concatenation to a name later passed to text()
    for func in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
        def assembled(value) -> bool:
            # f-string, + / %, or a .join / .replace / .format call: text put together here
            return isinstance(value, (ast.JoinedStr, ast.BinOp)) or (
                isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
                and value.func.attr in ("join", "replace", "format"))
        built = {t.id for n in ast.walk(func) if isinstance(n, (ast.Assign, ast.AugAssign))
                 for t in (n.targets if isinstance(n, ast.Assign) else [n.target])
                 if isinstance(t, ast.Name) and assembled(n.value)}
        passed = {n.args[0].id for n in ast.walk(func)
                  if isinstance(n, ast.Call) and n.args and isinstance(n.args[0], ast.Name)
                  and getattr(n.func, "id", getattr(n.func, "attr", "")) == "text"}
        if (rel, func.name) in ASSEMBLED_IN_FUNCTION_BEFORE_THIS_CHANGE:
            continue
        assert not (built & passed), f"{rel}:{func.name} builds {sorted(built & passed)} in place"


def test_zz_every_before_text_was_compared():
    """Runs last in this file: each captured statement was compared by a test above."""
    missing = sorted(set(BEFORE) - USED)
    assert not missing, missing
