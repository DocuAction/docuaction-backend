"""FMT-003: the 1.1.0 correction is an effective-dated variant, inert by default.

What must hold (2026-12-05):
  * With no effective date (`FMT_003_V1_1_EFFECTIVE is None`, the shipped
    value) FMT-003, the rule registry and `rule_config_hash()` are exactly
    main's, for every delivery period. Pinned below against values measured
    from origin/main 40c1c5b0.
  * With an effective date, the version a run uses is decided by the
    DELIVERY'S PERIOD (audited snapshot date), never by the day the run
    happens: a period before the date always gets the 1.0.0 table, and so does
    a delivery whose period is unknown or unaudited.
  * A run's stored versions (run hash, per-rule history, every issue, the
    returned summary) all carry the one resolved version.
  * No other rule's output or version moves; severity, authority and
    correctability of FMT-003 do not move under either version.

The engine tests drive `run_quality_engine` against an in-memory stand-in for
the session (no PostgreSQL): they prove what the engine WRITES, not that a
database accepts it.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import types
import uuid
from datetime import date, datetime, timedelta

import pytest

from app.tefca_registry.rce import models as m
from app.tefca_registry.rce import quality_engine as qe
from app.tefca_registry.rce import quality_rules as qr

# ── values measured from origin/main 40c1c5b0 and from PR #265 (a857c78) ─────
# (qa-evidence/2026-12-05-overnight-execution/agent17-fmt003-effective-date/raw/
#  01_baseline_main_40c1c5b.log, 02_baseline_pr265_a857c78.log)
MAIN_RULE_CONFIG_HASH = "93c49ab818a0431a7aac74bdd68183acfc0975189e0aa3eabe2ceaead291dd81"
MAIN_REGISTRY_DIGEST = "fdf74d2467229f1a4ab55dfb2daa18df4ecda017814f4ac9b2549635751477da"
MAIN_ZIP3_TABLE_DIGEST = "253486069036ecc643c4d98203cd755537463d90e315a05fcb388413fce26adb"
MAIN_FMT003_MATRIX_DIGEST = "87b19f8c0752e24481c2d5228531cd5fb2b0ec4baaba59808b70e85d77336706"
PR265_RULE_CONFIG_HASH = "592132a2fe922bb72c69aa0aaa7e30f0156d506cd63092631ad3fa109dc0291d"
PR265_FMT003_MATRIX_DIGEST = "95a12ca662a681760c0b3d997fbc16bd8aec81dccf7a24e5d0348f1e806e0d09"

EFFECTIVE = date(2026, 12, 1)
V1_1_RUN = {qr.RULE_VERSIONS_KEY: {"FMT-003": "1.1.0"}}

EXTRA_PAIRS = [("2015", "VA"), ("20152-1234", "VA"), ("20152", "va"), ("20152", "dc"),
               ("ABCDE", "VA"), ("", ""), ("20152", "XX"), ("96201", "AP"), ("09001", "AE"),
               ("20152", ""), ("", "VA"), (" 20152 ", " VA "), ("20135", "WV"), ("42223", "TN"),
               ("05501", "MA"), ("73301", "TX")]


def _sha(obj) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _fmt003(zip_value, state, dataset=None):
    ctx = qr.RecordContext(line_number=1, parse_status="ok", field_count=1,
                           values={"address_postalCode": zip_value, "address_state": state},
                           dataset=dict(dataset or {}))
    return qr.RULE_BY_ID["FMT-003"].evaluate(ctx) or []


def _matrix_digest(dataset=None) -> str:
    """Every 3-digit prefix x every USPS state (56,000 pairs) plus malformed,
    padded, lower-case and non-state inputs: the whole finding, text included."""
    states = sorted(qr.USPS_STATES)
    pairs = [(f"{p:03d}01", s) for p in range(1000) for s in states] + EXTRA_PAIRS
    out = []
    for z, s in pairs:
        out.append([z, s, [[f.rule_id, f.issue_type, f.severity, f.correction_authority,
                            f.field_name, f.original_value, f.suggested_value, f.description]
                           for f in _fmt003(z, s, dataset)]])
    assert len(out) == 56016
    return _sha(out)


def _registry_digest() -> str:
    return _sha([[r.rule_id, r.category, r.version, r.description, r.default_severity,
                  r.severity(), r.stage, r.evaluate.__name__,
                  r.applies.__name__ if r.applies else None, list(r.requires_fields),
                  list(r.requires_dataset), r.scope, list(r.external_sources)]
                 for r in qr.ALL_RULES])


# ── 1. default configuration is main ─────────────────────────────────────────

def test_the_variant_ships_inert():
    assert qr.FMT_003_V1_1_EFFECTIVE is None


def test_default_registry_versions_and_config_hash_equal_main():
    assert qr.RULE_SET_VERSION == "1.8.0"
    assert qr.RULE_BY_ID["FMT-003"].version == "1.0.0"
    assert _registry_digest() == MAIN_REGISTRY_DIGEST          # all 45 rules, every field
    assert qr.rule_config_hash() == MAIN_RULE_CONFIG_HASH
    assert qr.rule_config_hash({}) == MAIN_RULE_CONFIG_HASH
    assert qr.rule_config_hash(None) == MAIN_RULE_CONFIG_HASH


def test_the_1_0_0_table_is_main_s_table_verbatim():
    table = sorted((p, sorted(s)) for p, s in qr._ZIP3_TO_STATES.items())
    assert len(table) == 940
    assert _sha(table) == MAIN_ZIP3_TABLE_DIGEST
    assert qr._ZIP3_TO_STATES[201] == {"DC"}


def test_default_outputs_equal_main_for_the_whole_zip_state_matrix():
    assert _matrix_digest() == MAIN_FMT003_MATRIX_DIGEST
    # the dataset a default run really passes (no rule_versions key, dates set)
    assert _matrix_digest({"assessment_date": date(2026, 12, 5),
                           "snapshot_date": date(2026, 12, 2)}) == MAIN_FMT003_MATRIX_DIGEST


@pytest.mark.parametrize("zip_value,state,reported", [
    ("20152", "VA", True),      # the defect, preserved as recorded under 1.0.0
    ("20151", "VA", True), ("20166", "VA", True), ("20171", "VA", True), ("20190", "VA", True),
    ("20152", "DC", False),     # accepted under 1.0.0
    ("20135", "WV", True),
    ("20001", "DC", False), ("20001", "VA", True), ("22030", "VA", False),
])
def test_default_201xx_behaviour_is_1_0_0(zip_value, state, reported):
    result = _fmt003(zip_value, state)
    assert bool(result) is reported
    if zip_value.startswith("201") and reported:
        assert "normally allocated to DC," in result[0].description


@pytest.mark.parametrize("junk", [
    None, "1.1.0", ["FMT-003"], {"FMT-003": "1.0.0"}, {"FMT-003": "2.0.0"},
    {"FMT-003": None}, {"FMT-003": 1.1}, {"fmt-003": "1.1.0"}, {"FMT-002": "1.1.0"}, 0,
])
def test_anything_but_an_explicit_1_1_0_is_the_1_0_0_table_and_never_raises(junk):
    assert _matrix_digest({qr.RULE_VERSIONS_KEY: junk}) == MAIN_FMT003_MATRIX_DIGEST


# ── 2. the 1.1.0 variant is PR #265's behaviour, and only prefix 201 differs ──

def test_the_1_1_0_variant_reproduces_pr_265_outputs_exactly():
    assert _matrix_digest(V1_1_RUN) == PR265_FMT003_MATRIX_DIGEST
    assert qr.rule_config_hash({"FMT-003": "1.1.0"}) == PR265_RULE_CONFIG_HASH


def test_the_two_versions_differ_only_on_prefix_201():
    states = sorted(qr.USPS_STATES)
    differing = set()
    for p in range(1000):
        for s in states:
            z = f"{p:03d}01"
            old = [(f.issue_type, f.description) for f in _fmt003(z, s)]
            new = [(f.issue_type, f.description) for f in _fmt003(z, s, V1_1_RUN)]
            if old != new:
                differing.add((p, s))
    # 201/VA stops being reported; 201/DC starts; every other state on 201 is
    # still reported, with the expected state named VA instead of DC.
    assert {p for p, _ in differing} == {201}
    assert _fmt003("20152", "VA", V1_1_RUN) == []
    assert [f.issue_type for f in _fmt003("20152", "DC", V1_1_RUN)] == ["ZIP_STATE_MISMATCH"]
    # West Virginia is not admitted under either version.
    assert _fmt003("20135", "WV") and _fmt003("20135", "WV", V1_1_RUN)
    assert qr._ZIP3_TO_STATES_V1_1[201] == frozenset({"VA"})


def test_evaluating_under_1_1_0_never_modifies_the_1_0_0_table():
    before = _sha(sorted((p, sorted(s)) for p, s in qr._ZIP3_TO_STATES.items()))
    _matrix_digest(V1_1_RUN)
    assert _sha(sorted((p, sorted(s)) for p, s in qr._ZIP3_TO_STATES.items())) == before
    assert _matrix_digest() == MAIN_FMT003_MATRIX_DIGEST


@pytest.mark.parametrize("dataset", [None, V1_1_RUN])
def test_severity_authority_and_correctability_do_not_move(dataset):
    rule = qr.RULE_BY_ID["FMT-003"]
    assert rule.default_severity == qr.MEDIUM and rule.severity() == qr.MEDIUM
    assert rule.category == qr.CAT_FORMAT and rule.stage == "QUALITY"
    assert qr.NON_CORRECTABLE_RULES == frozenset({"FMT-003"})
    assert qr.AUTO_SAFE_RULES == frozenset({"FMT-001", "FMT-002", "FMT-004"})
    assert qr.SEVERITY_OVERRIDES == {}
    (finding,) = _fmt003("20001", "VA", dataset)
    assert (finding.rule_id, finding.issue_type, finding.severity,
            finding.correction_authority, finding.field_name, finding.original_value,
            finding.suggested_value) == (
        "FMT-003", "ZIP_STATE_MISMATCH", "MEDIUM", "HUMAN_REQUIRED",
        "address_postalCode", "20001 / VA", None)


def test_the_bucket_and_review_mappings_key_on_rule_and_issue_type_not_version():
    from app.reports.data import field_level_findings as flf
    from app.tefca_registry.rce import dq_review_bridge as bridge

    source = open(flf.__file__, encoding="utf-8").read()
    assert '"ZIP_STATE_MISMATCH": ("B2_OTHER", ("address_postalCode", "address_state"))' in source
    assert '"FMT-003": "DQ"' in open(bridge.__file__, encoding="utf-8").read()


# ── 3. the period gate ───────────────────────────────────────────────────────

def _resolve(snapshot, assessment=date(2026, 12, 5), *, audited=True, effective=EFFECTIVE):
    return qr.resolve_fmt_003_version(snapshot_date=snapshot, assessment_date=assessment,
                                      snapshot_audited=audited, effective=effective)


@pytest.mark.parametrize("snapshot", [None, date(2026, 9, 2), date(2026, 11, 3),
                                      date(2026, 12, 2), date(2027, 6, 1)])
def test_with_no_effective_date_every_period_is_1_0_0(snapshot):
    resolution = qr.resolve_fmt_003_version(snapshot_date=snapshot, snapshot_audited=True,
                                            assessment_date=date(2026, 12, 5))
    assert (resolution.version, resolution.reason) == ("1.0.0", "no_effective_date")
    assert qr.run_rule_versions(resolution) == {}


@pytest.mark.parametrize("snapshot,assessment,audited,version,reason", [
    # periods before the effective date ALWAYS get 1.0.0, whenever they are run
    (date(2026, 11, 3), date(2026, 11, 8), True, "1.0.0", "snapshot_date_before_effective_date"),
    (date(2026, 11, 3), date(2026, 12, 5), True, "1.0.0", "snapshot_date_before_effective_date"),
    (date(2026, 11, 3), date(2027, 3, 1), True, "1.0.0", "snapshot_date_before_effective_date"),
    (date(2026, 11, 30), date(2026, 12, 5), True, "1.0.0", "snapshot_date_before_effective_date"),
    (date(2026, 9, 2), date(2026, 12, 5), True, "1.0.0", "snapshot_date_before_effective_date"),
    # an unknown or unaudited period is never treated as new
    (None, date(2026, 12, 5), True, "1.0.0", "snapshot_date_absent"),
    (None, date(2027, 3, 1), False, "1.0.0", "snapshot_date_absent"),
    (date(2026, 12, 2), date(2026, 12, 5), False, "1.0.0", "snapshot_date_unaudited"),
    # a pinned as-of assessment of an earlier day keeps the earlier rule
    (date(2026, 12, 2), date(2026, 11, 30), True, "1.0.0", "assessment_date_before_effective_date"),
    (date(2026, 12, 2), None, True, "1.0.0", "assessment_date_before_effective_date"),
    # on/after the date, period and assessment both
    (date(2026, 12, 1), date(2026, 12, 1), True, "1.1.0",
     "snapshot_and_assessment_on_or_after_effective_date"),
    (date(2026, 12, 2), date(2026, 12, 5), True, "1.1.0",
     "snapshot_and_assessment_on_or_after_effective_date"),
    (date(2027, 1, 4), date(2027, 1, 9), True, "1.1.0",
     "snapshot_and_assessment_on_or_after_effective_date"),
])
def test_the_period_selects_the_version(snapshot, assessment, audited, version, reason):
    resolution = _resolve(snapshot, assessment, audited=audited)
    assert (resolution.version, resolution.reason) == (version, reason)
    assert qr.run_rule_versions(resolution) == ({} if version == "1.0.0" else {"FMT-003": "1.1.0"})
    assert resolution.as_dict() == {
        "version": version, "reason": reason, "effective_date": "2026-12-01",
        "snapshot_date": snapshot.isoformat() if snapshot else None,
        "assessment_date": assessment.isoformat() if assessment else None}


def test_the_resolver_reads_the_module_constant_when_not_told_otherwise(monkeypatch):
    monkeypatch.setattr(qr, "FMT_003_V1_1_EFFECTIVE", EFFECTIVE)
    assert qr.resolve_fmt_003_version(snapshot_date=date(2026, 12, 2), snapshot_audited=True,
                                      assessment_date=date(2026, 12, 5)).version == "1.1.0"
    assert qr.resolve_fmt_003_version(snapshot_date=date(2026, 11, 3), snapshot_audited=True,
                                      assessment_date=date(2026, 12, 5)).version == "1.0.0"


def test_the_caller_must_say_whether_the_snapshot_date_is_audited():
    with pytest.raises(TypeError):
        qr.resolve_fmt_003_version(snapshot_date=date(2026, 12, 2),
                                   assessment_date=date(2026, 12, 5), effective=EFFECTIVE)


#: The order main (40c1c5b) performs a run's first steps in, read from
#: quality_engine.run_quality_engine there: load the intake, add and flush the
#: run row, build the dataset, THEN read the D-12 env override.
MAIN_OPENING_ORDER = ["get_intake", "add:RceIngestionRun", "flush", "build_dataset",
                      "read_env_as_of"]


def _opening_order(monkeypatch, *, effective, assessment_as_of=None):
    events = []

    async def build(db, intake_id):
        events.append("build_dataset")
        return {}

    def read_env():
        events.append("read_env_as_of")
        return None
    monkeypatch.setattr(qe, "_build_dataset_context", build)
    monkeypatch.setattr(qe, "_proposed_assessment_as_of", read_env)
    monkeypatch.setattr(qr, "FMT_003_V1_1_EFFECTIVE", effective)
    intake = types.SimpleNamespace(id=uuid.uuid4(), headers=[], source_metadata=dict(DECEMBER),
                                   duplicate_of_intake_id=None)
    db = _Session(intake, [], events)
    try:
        asyncio.run(qe.run_quality_engine(db, intake.id, assessment_as_of=assessment_as_of))
        raised = None
    except ValueError as exc:
        raised = str(exc)
    first_history = next((i for i, e in enumerate(events)
                          if e == "add:RceRuleExecutionHistory"), len(events))
    return events[:first_history], raised, db


def test_default_run_performs_its_opening_steps_in_main_s_order(monkeypatch):
    """T-08: with no effective date nothing is done earlier or later than main
    does it. In particular the env override is read once, after the dataset."""
    events, raised, _ = _opening_order(monkeypatch, effective=None)
    assert raised is None
    assert events == MAIN_OPENING_ORDER


def test_default_run_refuses_a_future_date_exactly_where_main_does(monkeypatch):
    """Main refuses after the run row is added and the dataset is built (nothing
    is committed), and never reads the env override on that path. Unchanged."""
    events, raised, db = _opening_order(monkeypatch, effective=None,
                                        assessment_as_of=date.today() + timedelta(days=3))
    assert "in the future" in raised
    assert events == ["get_intake", "add:RceIngestionRun", "flush", "build_dataset"]
    assert not db.committed and db.issue_rows == []


def test_with_an_effective_date_the_env_override_is_still_read_exactly_once(monkeypatch):
    events, raised, _ = _opening_order(monkeypatch, effective=EFFECTIVE)
    assert raised is None
    assert events.count("read_env_as_of") == 1
    # resolved before the run row exists, because the run hash is INSERT-only
    assert events.index("read_env_as_of") < events.index("add:RceIngestionRun")


def test_the_default_path_source_keeps_main_s_statements():
    src = open(qe.__file__, encoding="utf-8").read()
    for statement in (
            "        started_at=variant[\"started_at\"] if variant else datetime.utcnow(),",
            "        pinned = assessment_as_of or _proposed_assessment_as_of()",
            '    dataset["assessment_date"] = pinned or run.started_at.date()',
            "    config_hash = rule_config_hash(rule_versions)"):
        assert src.count(statement) == 1, statement


def test_a_future_assessment_date_is_refused_before_anything_is_written(monkeypatch):
    """Variant active: refused before the version is resolved or a row added."""
    monkeypatch.setattr(qr, "FMT_003_V1_1_EFFECTIVE", EFFECTIVE)
    intake = types.SimpleNamespace(id=uuid.uuid4(), headers=[], source_metadata=dict(DECEMBER),
                                   duplicate_of_intake_id=None)
    db = _Session(intake, [])
    with pytest.raises(ValueError, match="in the future"):
        asyncio.run(qe.run_quality_engine(db, intake.id,
                                          assessment_as_of=date.today() + timedelta(days=3)))
    assert db.added == [] and db.issue_rows == [] and not db.committed


def test_a_bad_version_map_is_refused_before_any_record_is_evaluated():
    qr.validate_rule_versions({})
    qr.validate_rule_versions({"FMT-003": "1.1.0"})
    qr.validate_rule_versions({"FMT-003": "1.0.0"})
    with pytest.raises(ValueError):
        qr.validate_rule_versions({"FMT-003": "2.0.0"})
    with pytest.raises(ValueError):
        qr.validate_rule_versions({"FMT-002": "1.1.0"})


def test_only_a_snapshot_date_with_its_audit_fields_counts_as_audited():
    def intake(meta):
        return types.SimpleNamespace(source_metadata=meta)
    full = {"snapshot_date": "2026-12-02", "snapshot_date_basis": "ONC transmittal of 2026-12-03",
            "snapshot_date_recorded_by": "pm@example.org"}
    assert qe.snapshot_date_is_audited(intake(full)) is True
    assert qe.snapshot_date_is_audited(intake({"snapshot_date": "2026-12-02"})) is False
    assert qe.snapshot_date_is_audited(intake({**full, "snapshot_date_basis": "  "})) is False
    assert qe.snapshot_date_is_audited(intake({**full, "snapshot_date_recorded_by": None})) is False
    assert qe.snapshot_date_is_audited(intake(None)) is False


# ── 4. what a run writes (engine, in-memory session; no PostgreSQL) ──────────

RECORDS = [
    {"address_postalCode": "20152", "address_state": "VA", "name": "Chantilly Clinic"},
    {"address_postalCode": "20152", "address_state": "DC", "name": "Dulles Group"},
    {"address_postalCode": "20001", "address_state": "VA", "name": "Capitol Practice"},
    {"address_postalCode": "22030", "address_state": "VA", "name": "Fairfax Practice"},
    {"address_postalCode": "2015", "address_state": "va", "name": "Tab\tCo"},
]
AUDIT = {"snapshot_date_basis": "ONC transmittal naming the extract date",
         "snapshot_date_recorded_by": "pm@example.org"}
NOVEMBER = {"snapshot_date": "2026-11-03", **AUDIT}
DECEMBER = {"snapshot_date": "2026-12-02", **AUDIT}


class _Result:
    def __init__(self, scalar=None, rows=()):
        self._scalar, self._rows = scalar, list(rows)

    def scalar(self):
        return self._scalar

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)


class _Session:
    """Just enough of AsyncSession for run_quality_engine. Records what is written."""

    def __init__(self, intake, records, events=None):
        self.intake, self.records = intake, records
        self.issue_rows, self.added, self.committed = [], [], False
        self.events = events if events is not None else []

    async def get(self, model, key):
        self.events.append("get_intake")
        return self.intake

    def add(self, obj):
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        self.added.append(obj)
        self.events.append("add:" + type(obj).__name__)

    async def flush(self):
        self.events.append("flush")
        return None

    async def execute(self, statement, params=None):
        if isinstance(params, list):
            self.issue_rows.extend(params)
            return _Result()
        if "count(" in str(statement).lower():
            return _Result(scalar=len(self.records))
        return _Result(rows=self.records)

    async def commit(self):
        self.committed = True


def _run(metadata, monkeypatch, *, effective, assessment_as_of=None):
    async def no_cross_record_facts(db, intake_id):
        return {}
    monkeypatch.setattr(qe, "_build_dataset_context", no_cross_record_facts)
    monkeypatch.setattr(qr, "FMT_003_V1_1_EFFECTIVE", effective)
    monkeypatch.delenv(qe.PROPOSED_ASSESSMENT_AS_OF_ENV, raising=False)
    intake = types.SimpleNamespace(
        id=uuid.uuid4(), headers=["name", "address_postalCode", "address_state"],
        source_metadata=dict(metadata or {}), duplicate_of_intake_id=None,
        received_at=datetime(2026, 12, 3))
    records = [types.SimpleNamespace(id=uuid.uuid4(), line_number=i + 2, parse_status="ok",
                                     field_count=3, parsed=dict(values))
               for i, values in enumerate(RECORDS)]
    db = _Session(intake, records)
    summary = asyncio.run(qe.run_quality_engine(db, intake.id, executed_by="test",
                                                assessment_as_of=assessment_as_of))
    run = next(o for o in db.added if isinstance(o, m.RceIngestionRun))
    history = {h.rule_id: h for h in db.added if isinstance(h, m.RceRuleExecutionHistory)}
    line_of = {r.id: r.line_number for r in records}
    issues = sorted(
        (line_of.get(i["source_record_id"], 0), i["rule_id"], i["rule_version"], i["issue_type"],
         i["severity"], i["field_name"] or "", i["original_value"] or "",
         i["suggested_value"] or "", i["correction_authority"], i["description"],
         i["resolution"])
        for i in db.issue_rows)
    assert db.committed and summary["every_record_evaluated"]
    return types.SimpleNamespace(summary=summary, run=run, history=history, issues=issues)


def _fmt003_pairs(result):
    return sorted(i[6] for i in result.issues if i[1] == "FMT-003")


def _other_rules(result):
    return [i for i in result.issues if i[1] != "FMT-003"]


def _history_versions(result):
    return {rule_id: h.rule_version for rule_id, h in result.history.items()}


REGISTRY_VERSIONS = {r.rule_id: r.version for r in qr.RULES}
FMT003_1_0_0_PAIRS = ["20001 / VA", "2015 / VA", "20152 / VA"]
FMT003_1_1_0_PAIRS = ["20001 / VA", "2015 / VA", "20152 / DC"]


@pytest.mark.parametrize("metadata", [None, NOVEMBER, DECEMBER,
                                      {"snapshot_date": "2026-12-02"}])
def test_default_run_writes_main_s_versions_hash_and_metadata_for_every_period(
        metadata, monkeypatch):
    result = _run(metadata, monkeypatch, effective=None)
    assert result.run.rule_config_hash == MAIN_RULE_CONFIG_HASH
    assert result.summary["rule_config_hash"] == MAIN_RULE_CONFIG_HASH
    assert result.run.rule_set_version == result.summary["rule_set_version"] == "1.8.0"
    assert _history_versions(result) == REGISTRY_VERSIONS
    assert _fmt003_pairs(result) == FMT003_1_0_0_PAIRS
    assert {i[2] for i in result.issues if i[1] == "FMT-003"} == {"1.0.0"}
    # exactly the four keys main writes: no fmt_003 block while inert
    assert sorted(result.run.assessment_metadata) == [
        "assessment_date", "br_npi_trtmnt_basis_active", "six_case_logic_active", "source"]


def test_a_period_on_or_after_the_date_runs_1_1_0_and_all_four_stamps_agree(monkeypatch):
    result = _run(DECEMBER, monkeypatch, effective=EFFECTIVE)
    # run row, returned summary, per-rule history, every FMT-003 issue
    assert result.run.rule_config_hash == PR265_RULE_CONFIG_HASH
    assert result.summary["rule_config_hash"] == PR265_RULE_CONFIG_HASH
    assert result.history["FMT-003"].rule_version == "1.1.0"
    assert {i[2] for i in result.issues if i[1] == "FMT-003"} == {"1.1.0"}
    assert _fmt003_pairs(result) == FMT003_1_1_0_PAIRS
    assert result.history["FMT-003"].issues_generated == 3
    assert result.history["FMT-003"].execution_status == "COMPLETE"
    # the set version does not move, and no other rule's version does
    assert result.run.rule_set_version == "1.8.0"
    assert {k: v for k, v in _history_versions(result).items() if k != "FMT-003"} == {
        k: v for k, v in REGISTRY_VERSIONS.items() if k != "FMT-003"}
    block = result.run.assessment_metadata["fmt_003"]
    assert block["version"] == "1.1.0" and block["effective_date"] == "2026-12-01"
    assert block["snapshot_date"] == "2026-12-02"
    assert block["reason"] == "snapshot_and_assessment_on_or_after_effective_date"
    assert block["duplicate_of_intake_id"] is None


@pytest.mark.parametrize("metadata,reason", [
    (NOVEMBER, "snapshot_date_before_effective_date"),
    (None, "snapshot_date_absent"),
    ({"snapshot_date": "2026-12-02"}, "snapshot_date_unaudited"),
])
def test_a_historical_or_unknown_period_run_today_stays_1_0_0_and_says_why(
        metadata, reason, monkeypatch):
    """The re-run path: effective date in force, the run happens TODAY, the
    delivery is of an earlier (or unknown) period. Everything it writes is what
    main writes, plus the reason."""
    baseline = _run(metadata, monkeypatch, effective=None)
    result = _run(metadata, monkeypatch, effective=EFFECTIVE)
    assert result.run.rule_config_hash == MAIN_RULE_CONFIG_HASH
    assert result.summary["rule_config_hash"] == MAIN_RULE_CONFIG_HASH
    assert _history_versions(result) == REGISTRY_VERSIONS
    assert result.issues == baseline.issues
    assert _fmt003_pairs(result) == FMT003_1_0_0_PAIRS
    block = result.run.assessment_metadata["fmt_003"]
    assert (block["version"], block["reason"]) == ("1.0.0", reason)
    without_block = {k: v for k, v in result.run.assessment_metadata.items() if k != "fmt_003"}
    assert without_block == baseline.run.assessment_metadata


def test_a_pinned_assessment_before_the_date_keeps_1_0_0(monkeypatch):
    result = _run(DECEMBER, monkeypatch, effective=EFFECTIVE,
                  assessment_as_of=EFFECTIVE - timedelta(days=1))
    assert result.run.rule_config_hash == MAIN_RULE_CONFIG_HASH
    assert result.history["FMT-003"].rule_version == "1.0.0"
    assert _fmt003_pairs(result) == FMT003_1_0_0_PAIRS
    assert result.run.assessment_metadata["fmt_003"]["reason"] == (
        "assessment_date_before_effective_date")


def test_no_other_rule_s_findings_move_between_a_1_0_0_and_a_1_1_0_run(monkeypatch):
    old = _run(DECEMBER, monkeypatch, effective=None)
    new = _run(DECEMBER, monkeypatch, effective=EFFECTIVE)
    assert _other_rules(old) and _other_rules(old) == _other_rules(new)
    assert {i[1] for i in _other_rules(old)} >= {"FMT-001", "FMT-002", "FMT-004"}

    def other_history(result):
        return {k: (h.rule_version, h.issues_generated, h.records_evaluated, h.execution_status)
                for k, h in result.history.items() if k != "FMT-003"}
    assert other_history(old) == other_history(new)


def test_issue_row_stamps_the_run_s_version_only_for_the_rule_it_names():
    finding = qr.Finding("FMT-003", "ZIP_STATE_MISMATCH", "MEDIUM", "d", "HUMAN_REQUIRED")
    other = qr.Finding("FMT-002", "STATE_NOT_USPS_CODE", "MEDIUM", "d", "HUMAN_REQUIRED")
    args = (uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), 1, datetime(2026, 12, 5),
            datetime(2026, 12, 5))
    assert qe._issue_row(finding, *args)["rule_version"] == "1.0.0"
    assert qe._issue_row(finding, *args, {})["rule_version"] == "1.0.0"
    assert qe._issue_row(finding, *args, {"FMT-003": "1.1.0"})["rule_version"] == "1.1.0"
    assert qe._issue_row(other, *args, {"FMT-003": "1.1.0"})["rule_version"] == "1.0.0"
