"""
P4 — the data-quality rule set. Configuration-driven, versioned, deterministic.

SEVERITY IS DERIVED FROM THE PROFILE, NOT FROM INTUITION
────────────────────────────────────────────────────────
Every severity here is justified by what P0 actually measured. Two decisions in
particular were made against the profile rather than against the column name:

  MISSING NPI — 4,584 of 23,566 records (19.45%) carry no NPI. That is a fifth
  of the TEFCA population, and health information networks, clearinghouses and
  public health agencies have no reason to hold one. Severity INFORMATIONAL,
  and the rule NEVER converts absence into an entity failure. Whether Medicare
  evidence applies is an APPLICABILITY question decided in D2, not a data-
  quality verdict.

  MISSING HCID / purposesofuse — HCID is populated on 100% of records and
  purposesofuse on 98.25%. Neither has a documented business requirement in
  DocuAction's possession, so both default to INFORMATIONAL. They are
  configuration values (`SEVERITY_OVERRIDES`) precisely so that a real
  requirement, once established, is a config change and not a code change.

  ZIP — the profile found 1,627 records whose ZIP lost its leading zero to a
  spreadsheet round-trip. Zero-padding is deterministic and non-substantive, so
  it is AUTO_SAFE. What is NOT done is inferring or rewriting a city or state
  from a ZIP: that would change an address on the strength of a lookup table,
  which is a substantive identity edit.

CONFIDENCE IS NOT AUTHORITY
A rule may be certain what a value should be and still have no authority to
change it. `suggested_confidence` and `correction_authority` are separate fields
and are never derived from one another. Identity, organisation name and
relationship edits are HUMAN_REQUIRED at any confidence.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from types import MappingProxyType
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from app.tefca_registry.rce.field_map import (
    NON_PROVIDER_HL7_ROLES,
    OBSERVED_ACTIVE_VALUES,
    OBSERVED_SEQUOIA_ORG_TYPES,
    ORG_NODE_TYPE_VOCABULARY,
    PURPOSE_VOCABULARY,
    SUSPECTED_PURPOSE_VARIANTS,
    classify_purpose_tokens,
    is_oid_syntax,
    normalize_active,
    normalize_naic,
    split_doa_references,
    split_purpose_tokens,
)

#: 1.3.0 — September 2026 snapshot: quote-aware reading, `active` normalisation
#: (CON-003), organizationNodeType vocabulary (CON-004), NAIC for payers
#: (SO-002), purpose-of-use vocabulary (PUR-001/002), delegated-authority OID
#: syntax and resolution (DOA-001/002), partOf resolution against the registry
#: (INT-002), inactive new entrants (ACT-001), duplicate `id` guard (SCH-003).
#: 1.4.0 — October 2026 wording correction: INT-003 (1.1.0) states that direct
#: technical parenting to a QHIN alone does not prove an invalid agreement
#: chain. No rule condition, severity or disposition changed; issues raised
#: under 1.3.0 and earlier keep their stored rule_version and text.
#: 1.5.0 — business rule BR-NPI-TRTMNT-001 (see `npi_requirement_basis`):
#: NPI-001 (1.3.0) also requires an NPI when `purposesofuse` contains the exact
#: token T-TRTMNT, for assessments on/after 2026-10-25. Issue type, severity and
#: authority are unchanged (NPI_REQUIRED, HIGH, HUMAN_REQUIRED); only the
#: predicate widened. Earlier runs keep their stored rule_version and text.
#: 1.6.0 — NPI-001 1.4.0: the six NPI applicability decision cases (methodology v1.4,
#: revision 2026-10-25; Treatment XP SOP v2.0 §7/§8) decide the presence finding for
#: assessments on/after 2026-10-26. Case 1 keeps NPI_REQUIRED (HIGH, HUMAN_REQUIRED);
#: cases 3 and 5 raise NPI_APPLICABILITY_UNRESOLVED (MEDIUM, HUMAN_REQUIRED) instead of
#: the informational NPI_NOT_SUPPLIED, because the NPI is not assumed optional there;
#: case 4 stays NPI_NOT_SUPPLIED. The finding carries the case, the exchange-direction
#: provenance, the snapshot/assessment/governing/software dates and never a bucket,
#: a hold, a correction or an approval (see npi_applicability.py; curation exempts
#: NPI-001 from automatic HELD). Earlier runs keep their stored rule_version and text.
#: 1.7.0 — EXC-001 (metadata-only, stage VERIFICATION): a SAM public-extract
#: supplementary screen CANDIDATE match now writes a ledger finding
#: (SAM_EXTRACT_CANDIDATE, HIGH, HUMAN_REQUIRED) beside the evidence row it
#: already wrote, so the analyst worklist and findings export see it. The
#: finding is a candidate requiring determination — NEVER a confirmed
#: exclusion, and its absence is never exclusion clearance. No executed
#: quality rule changed; earlier runs keep their stored rule_version and text.
#: 1.8.0 — ACT-001's comparison population (quality_engine new_entrant_ids) is
#: now the most recent COMPARABLE earlier delivery
#: (delivery_delta.comparable_previous_delivery), never a smoke-test or
#: synthetic intake that merely arrived last. October 2026: the 3-record
#: smoke-test predecessor flagged 21 records as inactive new entrants that
#: were present (and held) in the real September delivery. The rule predicate
#: is unchanged; its input population is corrected (ACT-001 1.3.0 → 1.4.0).
#: Earlier runs keep their stored rule_version and text.
RULE_SET_VERSION = "1.8.0"

# ── categories ───────────────────────────────────────────────────────────────

CAT_SCHEMA = "SCH"
CAT_IDENTIFIER = "ID"
CAT_NPI = "NPI"
CAT_REQUIRED = "REQ"
CAT_FORMAT = "FMT"
CAT_CONTENT = "CON"
CAT_INTEGRITY = "INT"
CAT_BUSINESS = "BUS"
CAT_RECONCILIATION = "REC"
CAT_EXCLUSION = "EXC"

# ── severities and authorities ───────────────────────────────────────────────

CRITICAL, HIGH, MEDIUM, LOW, INFO = (
    "CRITICAL", "HIGH", "MEDIUM", "LOW", "INFORMATIONAL")

AUTO_SAFE = "AUTO_SAFE"
HUMAN_REQUIRED = "HUMAN_REQUIRED"
QA_REQUIRED = "QA_REQUIRED"
NO_CORRECTION = "NO_CORRECTION"

#: Severity overrides, by rule id. THE configuration surface: a business
#: requirement that makes HCID mandatory is one line here, reviewed and
#: versioned, rather than an edit buried in rule logic.
SEVERITY_OVERRIDES: Dict[str, str] = {}

USPS_STATES = frozenset(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO "
    "MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY "
    "DC PR VI GU AS MP".split()
)

_TEST_NAME_PATTERN = re.compile(
    r"(^|[\s\-_])test([\s\-_]|$)|doa[-_]test|donotuse|do[-_]not[-_]use|dummy",
    re.IGNORECASE)


@dataclass
class Finding:
    """One rule firing on one record."""

    rule_id: str
    issue_type: str
    severity: str
    description: str
    correction_authority: str
    field_name: Optional[str] = None
    original_value: Optional[str] = None
    suggested_value: Optional[str] = None
    suggested_source: Optional[str] = None
    suggested_confidence: Optional[str] = None


@dataclass
class Rule:
    """One versioned quality rule."""

    rule_id: str
    category: str
    version: str
    description: str
    #: (record_context) -> list of Findings. Pure and deterministic.
    evaluate: Callable[["RecordContext"], List[Finding]]
    default_severity: str = MEDIUM
    #: Where the rule fires. QUALITY rules are executed by the quality engine
    #: over Area 1; VERIFICATION and PROMOTION rules are metadata for findings
    #: written by later stages (NPPES outcomes, identifier conflicts) so that
    #: the one ledger can name their rule id, version and severity.
    stage: str = "QUALITY"
    #: Applicability declaration (issue-history slice). All optional: a rule
    #: with `applies=None` is UNDECLARED and its per-record outcome is "U"
    #: (unqualified), never a pass. `applies(ctx)` is a pure predicate that
    #: must be True whenever `evaluate(ctx)` can return a finding; a rule it
    #: marks not-applicable must return no finding (checked by a consistency
    #: test over a fixture corpus). The declaration is part of the rule's
    #: identity for comparability: see `declaration_hash`.
    applies: Optional[Callable[["RecordContext"], bool]] = None
    #: Delivered fields that must be non-empty for the rule to apply.
    requires_fields: Tuple[str, ...] = ()
    #: In-delivery facts the rule reads (keys of `RecordContext.dataset`).
    requires_dataset: Tuple[str, ...] = ()
    #: "RECORD" (evaluated per record) or "RUN" (population level).
    scope: str = "RECORD"
    #: Outside sources the rule depends on. Empty for QUALITY rules.
    external_sources: Tuple[str, ...] = ()

    @property
    def declared(self) -> bool:
        return self.applies is not None

    def severity(self) -> str:
        return SEVERITY_OVERRIDES.get(self.rule_id, self.default_severity)


@dataclass
class RecordContext:
    """Everything a rule may see about one record.

    Cross-record facts (duplicate identifiers, parent resolution) arrive in
    `dataset` — precomputed once per run rather than re-derived per record,
    which is what keeps 23,566 records × 25 rules tractable.
    """

    line_number: int
    parse_status: str
    field_count: int
    values: Dict[str, str]
    dataset: Dict[str, Any] = field(default_factory=dict)

    def get(self, name: str) -> str:
        return (self.values.get(name) or "").strip()


# ── SCH — schema ─────────────────────────────────────────────────────────────

def _sch_001(ctx: RecordContext) -> List[Finding]:
    if ctx.parse_status == "ok":
        return []
    return [Finding(
        "SCH-001", "FIELD_COUNT_MISMATCH", CRITICAL,
        f"Line {ctx.line_number} split into {ctx.field_count} fields; the "
        f"delivered schema has {ctx.dataset.get('expected_field_count', 41)}. "
        f"The row is preserved verbatim and is NOT mapped positionally, because "
        f"a shifted mapping silently corrupts every value past the defect.",
        NO_CORRECTION, field_name=None,
        original_value=f"{ctx.field_count} fields")]


def _sch_002(ctx: RecordContext) -> List[Finding]:
    """Columns delivered entirely empty. Reported ONCE per run, not per record —
    23,566 identical issues would bury the ledger. Handled by the engine as a
    dataset-level finding; this per-record rule is intentionally a no-op."""
    return []


# ── ID — identifiers ─────────────────────────────────────────────────────────

def _id_001(ctx: RecordContext) -> List[Finding]:
    value = ctx.get("id")
    if not value:
        return [Finding(
            "ID-001", "MISSING_SOURCE_ID", CRITICAL,
            "The record carries no `id`. `id` is the only field observed to be "
            "unique in the delivery and is this system's identity key; without "
            "it the record cannot be resolved or promoted.",
            NO_CORRECTION, field_name="id")]
    return []


def _id_002(ctx: RecordContext) -> List[Finding]:
    if ctx.get("HCID"):
        return []
    return [Finding(
        "ID-002", "MISSING_HCID", INFO,
        "No HCID supplied. HCID was populated on 100% of records in the "
        "profiled delivery, so absence is unusual — but no business requirement "
        "establishing HCID as mandatory is in DocuAction's possession, so this "
        "is INFORMATIONAL. Raise the severity in SEVERITY_OVERRIDES if a "
        "requirement is established.",
        NO_CORRECTION, field_name="HCID")]


def _id_003(ctx: RecordContext) -> List[Finding]:
    value = ctx.get("HCID")
    dupes = ctx.dataset.get("hcid_duplicates") or {}
    if value and value in dupes:
        return [Finding(
            "ID-003", "DUPLICATE_HCID", MEDIUM,
            f"HCID {value} appears on {dupes[value]} records in this delivery. "
            f"An HCID is expected to identify one home community; a shared "
            f"value requires analyst determination and is not auto-merged.",
            HUMAN_REQUIRED, field_name="HCID", original_value=value)]
    return []


def _id_004(ctx: RecordContext) -> List[Finding]:
    return []  # AAID absence is normal (68.4% of records); nothing to report.


def _id_005(ctx: RecordContext) -> List[Finding]:
    if ctx.get("TEFCAID"):
        return []
    return [Finding(
        "ID-005", "MISSING_TEFCAID", HIGH,
        "No TEFCAID supplied. TEFCAID was populated on 100% of records in the "
        "profiled delivery.",
        NO_CORRECTION, field_name="TEFCAID")]


def _id_006(ctx: RecordContext) -> List[Finding]:
    value = ctx.get("TEFCAID")
    dupes = ctx.dataset.get("tefcaid_duplicates") or {}
    if not value or value not in dupes:
        return []
    return [Finding(
        "ID-006", "SHARED_TEFCAID", INFO,
        f"TEFCAID {value} is shared by {dupes[value]} records. Observed in the "
        f"delivery to indicate an organisation FAMILY — one TEFCAID covering a "
        f"health system and its facilities — not a duplicate entity. Recorded "
        f"so the relationship is visible; the records are NOT merged, because "
        f"merging them would collapse distinct organisations.",
        NO_CORRECTION, field_name="TEFCAID", original_value=value)]


# ── NPI ──────────────────────────────────────────────────────────────────────
#
# RULE SET 1.2.0 — ONE PRIMARY FINDING PER VALUE
# ─────────────────────────────────────────────
# Order of evaluation: applicability → presence → length → numeric format →
# Luhn (80840). A value that fails length is not evaluated for format or
# checksum; a value that fails format is not evaluated for checksum. Each rule
# below guards on the stages before it, so the engine — which executes the rules
# independently — still produces exactly one primary NPI finding per value.
#
# Historical rows written under 1.1.0 keep their issue types; the mapping to the
# 1.2.0 vocabulary is `LEGACY_ISSUE_TYPES`.

NPI_FORMAT = re.compile(r"^[0-9]{10}$")

#: Issue types written by 1.0.0/1.1.0 and what they became in 1.2.0. Existing
#: rows are never rewritten; readers use this to present both generations in
#: one vocabulary.
LEGACY_ISSUE_TYPES: Dict[str, List[str]] = {
    "NPI_MALFORMED": ["NPI_LENGTH_INVALID", "NPI_FORMAT_INVALID"],
    "NPI_CHECK_DIGIT_FAILED": ["NPI_CHECKSUM_INVALID"],
}

#: Organisation classes that can be expected to hold an NPI at all.
_NPI_BEARING_ORG_TYPES = frozenset({"Participant", "Subparticipant"})

#: BR-NPI-TRTMNT-001 — "Under purposeofuse, T-TRTMNT requires an NPI."
#: Business clarification from Meley, relayed by Imran Siddiqui (AGT) on
#: 2026-10-25. A clarification of this one requirement, NOT an acceptance of the
#: methodology as a whole. Exact token; T-TREAT and other purposes are NOT
#: covered (no supporting policy). Effective for assessments dated on/after
#: BR_NPI_TRTMNT_EFFECTIVE; an assessment dated earlier keeps the 1.2.0
#: predicate, so historical runs are never silently re-interpreted.
BR_NPI_TRTMNT_RULE_ID = "BR-NPI-TRTMNT-001"
BR_NPI_TRTMNT_TOKEN = "T-TRTMNT"
BR_NPI_TRTMNT_EFFECTIVE = date(2026, 10, 25)

BASIS_PROFILE_ROLE = "PROFILE_ROLE"
BASIS_PURPOSE_T_TRTMNT = "PURPOSE_T_TRTMNT"

#: Six-case assignment (NPI-001 1.4.0): effective for assessments on/after this date.
#: Imported from the pure module so there is exactly one definition.
from app.tefca_registry.rce import npi_applicability as npa  # noqa: E402
NPI_CASES_EFFECTIVE = npa.CASES_SOFTWARE_EFFECTIVE_DATE


def assessment_date(ctx: RecordContext) -> date:
    """The date the run is assessing AS OF. `RecordContext.dataset` carries it
    (`assessment_date`, a date or ISO string) — the quality engine sets it to the
    run's start; a context without one is a current assessment (today)."""
    raw = ctx.dataset.get("assessment_date")
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str) and raw.strip():
        return date.fromisoformat(raw.strip()[:10])
    # Near-unreachable in production (the engine always sets the date), but a
    # silent wall-clock fallback is exactly what D-12 exists to make visible.
    import logging
    logging.getLogger(__name__).warning(
        "RecordContext.dataset carries no assessment_date; falling back to "
        "date.today() — this run's date-gated rule bases depend on wall clock.")
    return date.today()


def purpose_requires_npi(ctx: RecordContext) -> bool:
    """BR-NPI-TRTMNT-001 predicate: the delivered `purposesofuse` list, split on
    its documented separators with surrounding whitespace removed, contains the
    exact token T-TRTMNT, and the assessment is on/after the effective date.
    Membership, not substring: `T-TRTMNT-X` or `XT-TRTMNT` do not match."""
    if assessment_date(ctx) < BR_NPI_TRTMNT_EFFECTIVE:
        return False
    return BR_NPI_TRTMNT_TOKEN in split_purpose_tokens(ctx.get("purposesofuse"))


def npi_requirement_basis(ctx: RecordContext) -> Optional[str]:
    """WHY this record requires an NPI, or None if nothing requires one.

    PROFILE_ROLE (1.2.0): Participant/Subparticipant whose `hl7orgrole` is
    populated and not in `NON_PROVIDER_HL7_ROLES`. An EMPTY role imposes nothing
    on this basis — the field is populated on 0.25% of the profiled delivery.

    PURPOSE_T_TRTMNT (1.3.0, BR-NPI-TRTMNT-001): `purposesofuse` contains
    T-TRTMNT. Deliberately independent of `hl7orgrole` (blank role must not
    suppress it), of `sequoiaorgtype` (Participant/Subparticipant labels must
    not suppress it) and of `active` (source status is a separate fact).

    A record with neither basis: absence of an NPI is a fact (NPI_NOT_SUPPLIED,
    INFORMATIONAL), never a failure. Nothing here infers that an NPI is never
    required when T-TRTMNT is absent — other documented bases still apply.
    This function is the single place the requiredness decision lives.
    """
    if ctx.get("sequoiaorgtype") in _NPI_BEARING_ORG_TYPES:
        role = ctx.get("hl7orgrole")
        if role and role not in NON_PROVIDER_HL7_ROLES:
            return BASIS_PROFILE_ROLE
    if purpose_requires_npi(ctx):
        return BASIS_PURPOSE_T_TRTMNT
    return None


def npi_required(ctx: RecordContext) -> bool:
    """Does this record REQUIRE an NPI (on any documented basis)?"""
    return npi_requirement_basis(ctx) is not None


def snapshot_date(ctx: RecordContext):
    """The delivery's population (snapshot) date as the quality engine places it in
    `dataset["snapshot_date"]` — read ONLY from the intake's audited
    `source_metadata["snapshot_date"]` (quality_engine.snapshot_date_from_metadata).
    `received_at` is the registrant-stated receipt date and is never used. None when
    absent: it is NEVER replaced by the receipt date or the assessment date."""
    return npa._as_date(ctx.dataset.get("snapshot_date"))


def npi_case(ctx: RecordContext) -> "npa.CaseAssignment":
    """The record's six-case assignment from `purposesofuse` and `NPI`, raw values kept."""
    return npa.assign_case(ctx.values.get("purposesofuse"), ctx.values.get("NPI"))


def npi_applicability(ctx: RecordContext, assignment=None) -> "npa.ApplicabilityAssessment":
    """Requirement and deadline applicability for the record (separate from the finding)."""
    assignment = assignment or npi_case(ctx)
    return npa.assess_applicability(
        assignment, snapshot_date=snapshot_date(ctx), assessment_date=assessment_date(ctx),
        exchange_direction=npa.exchange_direction_from_record(ctx.get("organizationNodeType")))


def _npi_001(ctx: RecordContext) -> List[Finding]:
    """Presence, decided by the six applicability cases (1.4.0) on top of the unchanged
    profile-role basis (1.2.0).

    Case 1 / profile role → NPI_REQUIRED, HIGH, HUMAN_REQUIRED: a requiredness review finding
    for analyst determination — NOT an exclusion, NOT a bucket, NOT a hold (curation exempts
    NPI-001), NOT a final non-compliance. Cases 3 and 5 → NPI_APPLICABILITY_UNRESOLVED, MEDIUM,
    HUMAN_REQUIRED: review required, the NPI is not assumed optional. Case 4 → NPI_NOT_SUPPLIED,
    INFO. Cases 2 and 6 (NPI supplied) raise nothing here; validity (NPI-002/004/003) and
    verification are separate rules. Assessments dated before NPI_CASES_EFFECTIVE keep the
    1.3.0 behaviour (cases 3 and 5 recorded as NPI_NOT_SUPPLIED).
    """
    if ctx.get("NPI"):
        return []
    basis = npi_requirement_basis(ctx)
    assignment = npi_case(ctx)
    cases_effective = assessment_date(ctx) >= NPI_CASES_EFFECTIVE
    applicability = npi_applicability(ctx, assignment) if cases_effective else None
    facts = (" " + npa.describe(assignment, applicability)) if applicability else ""
    if basis == BASIS_PURPOSE_T_TRTMNT:
        return [Finding(
            "NPI-001", "NPI_REQUIRED", HIGH,
            f"No NPI supplied, and {BR_NPI_TRTMNT_RULE_ID} requires one: "
            f"purposesofuse={ctx.get('purposesofuse')!r} contains "
            f"{BR_NPI_TRTMNT_TOKEN} (hl7orgrole={ctx.get('hl7orgrole')!r}, "
            f"sequoiaorgtype={ctx.get('sequoiaorgtype')!r}, "
            f"active={ctx.get('active')!r} recorded, not consulted). Review "
            f"finding for analyst determination; an NPI is never inferred or "
            f"looked up on the organisation's behalf. Observation only: requirement "
            f"applicability and the governing date are assessed separately and no "
            f"compliance determination is made here.{facts}",
            HUMAN_REQUIRED, field_name="NPI")]
    if basis == BASIS_PROFILE_ROLE:
        return [Finding(
            "NPI-001", "NPI_REQUIRED", HIGH,
            f"No NPI supplied, and the record's profile requires one: "
            f"sequoiaorgtype={ctx.get('sequoiaorgtype')!r} with "
            f"hl7orgrole={ctx.get('hl7orgrole')!r} indicates a provider "
            f"organisation. Review finding for analyst determination; an NPI is never "
            f"inferred or looked up on the organisation's behalf.{facts}",
            HUMAN_REQUIRED, field_name="NPI")]
    if cases_effective and assignment.review_required:
        return [Finding(
            "NPI-001", "NPI_APPLICABILITY_UNRESOLVED", MEDIUM,
            f"No NPI supplied and whether one is required cannot be decided from the "
            f"delivered fields ({assignment.label}): {assignment.handling} The NPI is not "
            f"assumed optional; analyst review required. Not a hold, not a bucket, not a "
            f"compliance determination.{facts}",
            HUMAN_REQUIRED, field_name="NPI")]
    return [Finding(
        "NPI-001", "NPI_NOT_SUPPLIED", INFO,
        "No NPI supplied. This is legitimate for a large share of TEFCA "
        "entities — 4,584 of 23,566 records (19.45%) in the profiled delivery — "
        "and is never treated as a verification failure. Medicare applicability "
        f"is determined separately in D2.{facts}",
        NO_CORRECTION, field_name="NPI")]


def _npi_002(ctx: RecordContext) -> List[Finding]:
    """Length. A comma-separated cell is a multi-value cell, not a long NPI."""
    value = ctx.get("NPI")
    if not value:
        return []
    if "," in value:
        return [Finding(
            "NPI-002", "MULTIPLE_NPI_IN_ONE_FIELD", HIGH,
            f"The NPI field holds more than one value ({value!r}). Splitting it "
            f"automatically would assert which NPI belongs to this entity — an "
            f"identity decision. Held for analyst determination.",
            HUMAN_REQUIRED, field_name="NPI", original_value=value,
            suggested_confidence="LOW")]
    if len(value) != 10:
        return [Finding(
            "NPI-002", "NPI_LENGTH_INVALID", HIGH,
            f"NPI {value!r} is {len(value)} characters; an NPI is exactly 10 "
            f"digits. Preserved unaltered; an NPI is an identity field and is "
            f"never repaired automatically. Format and check digit were not "
            f"evaluated because the length is wrong.",
            HUMAN_REQUIRED, field_name="NPI", original_value=value)]
    return []


def _npi_004(ctx: RecordContext) -> List[Finding]:
    """Numeric format, evaluated only on a value of the right length."""
    value = ctx.get("NPI")
    if not value or "," in value or len(value) != 10:
        return []
    if NPI_FORMAT.match(value):
        return []
    return [Finding(
        "NPI-004", "NPI_FORMAT_INVALID", HIGH,
        f"NPI {value!r} is 10 characters but is not 10 digits (pattern "
        f"^[0-9]{{10}}$). Preserved unaltered; the check digit was not "
        f"evaluated because the value is not numeric.",
        HUMAN_REQUIRED, field_name="NPI", original_value=value)]


def _npi_003(ctx: RecordContext) -> List[Finding]:
    """Luhn check digit with the CMS 80840 prefix, on a well-formed value only."""
    value = ctx.get("NPI")
    if not value or not NPI_FORMAT.match(value):
        return []
    try:
        from app.services.npi_validator import validate_npi
        ok, message = validate_npi(value)
    except Exception:  # noqa: BLE001
        return []
    if ok:
        return []
    return [Finding(
        "NPI-003", "NPI_CHECKSUM_INVALID", HIGH,
        f"NPI {value} fails the CMS check digit ({message}). The value is "
        f"preserved and is NOT promoted as an identifier; NPPES remains the "
        f"identity authority. Held for analyst determination.",
        HUMAN_REQUIRED, field_name="NPI", original_value=value)]


def _not_a_quality_rule(ctx: RecordContext) -> List[Finding]:
    """Metadata-only rules are never executed over Area 1."""
    return []


# ── REQ — required fields ────────────────────────────────────────────────────

def _req_001(ctx: RecordContext) -> List[Finding]:
    value = ctx.get("sequoiaorgtype")
    if not value:
        return [Finding(
            "REQ-001", "MISSING_SEQUOIA_ORG_TYPE", CRITICAL,
            "No sequoiaorgtype. This is the authority for the entity's TEFCA "
            "class; without it the entity cannot be placed in the hierarchy. "
            "organizationNodeType is NOT a substitute — it describes technical "
            "exchange behaviour, not organisational classification.",
            NO_CORRECTION, field_name="sequoiaorgtype")]
    if value not in OBSERVED_SEQUOIA_ORG_TYPES:
        return [Finding(
            "REQ-001", "UNKNOWN_SEQUOIA_ORG_TYPE", HIGH,
            f"sequoiaorgtype {value!r} is outside the values observed in the "
            f"profiled delivery {list(OBSERVED_SEQUOIA_ORG_TYPES)}. Treated as "
            f"unknown rather than invalid — the delivery may legitimately carry "
            f"a value the profile did not see.",
            HUMAN_REQUIRED, field_name="sequoiaorgtype", original_value=value)]
    return []


def _req_002(ctx: RecordContext) -> List[Finding]:
    if ctx.get("name"):
        return []
    return [Finding(
        "REQ-002", "MISSING_NAME", CRITICAL,
        "No organisation name. The name is required to create an entity and is "
        "the only key available for organisation-level exclusion screening when "
        "no NPI exists.",
        NO_CORRECTION, field_name="name")]


def _req_003(ctx: RecordContext) -> List[Finding]:
    missing = [f for f in ("address_line", "address_city", "address_state",
                           "address_postalCode") if not ctx.get(f)]
    if not missing:
        return []
    return [Finding(
        "REQ-003", "INCOMPLETE_ADDRESS", MEDIUM,
        f"Address components missing: {', '.join(missing)}. The address of "
        f"record is built from the component fields; address_text is not used "
        f"because it holds the literal label 'Primary' on 75% of records.",
        NO_CORRECTION, field_name=missing[0])]


# ── FMT — format ─────────────────────────────────────────────────────────────

def _fmt_001(ctx: RecordContext) -> List[Finding]:
    """ZIP leading-zero restoration. The one AUTO_SAFE address transformation."""
    value = ctx.get("address_postalCode")
    if not value or "-" in value:
        return []
    digits = value.strip()
    if not digits.isdigit() or len(digits) >= 5:
        return []
    return [Finding(
        "FMT-001", "ZIP_LEADING_ZERO_STRIPPED", LOW,
        f"Postal code {value!r} is {len(digits)} digits. A leading zero was "
        f"almost certainly lost to a spreadsheet round-trip — 1,627 records in "
        f"the profiled delivery show the same pattern. Zero-padding to five "
        f"digits is deterministic and non-substantive, so it is AUTO_SAFE. The "
        f"original value is preserved in Area 1 and in the correction record.",
        AUTO_SAFE, field_name="address_postalCode", original_value=value,
        suggested_value=digits.zfill(5), suggested_source="ZERO_PAD",
        suggested_confidence="HIGH")]


def _fmt_002(ctx: RecordContext) -> List[Finding]:
    value = ctx.get("address_state")
    if not value:
        return []
    upper = value.strip().upper()
    if upper in USPS_STATES:
        if value != upper:
            return [Finding(
                "FMT-002", "STATE_CASE_NOT_CANONICAL", LOW,
                f"State code {value!r} is not upper-case. Case standardisation "
                f"of a state code is deterministic and non-substantive.",
                AUTO_SAFE, field_name="address_state", original_value=value,
                suggested_value=upper, suggested_source="UPPERCASE",
                suggested_confidence="HIGH")]
        return []
    return [Finding(
        "FMT-002", "STATE_NOT_USPS_CODE", MEDIUM,
        f"State {value!r} is not a USPS state or territory code. Preserved; a "
        f"state is part of the address of record and is not rewritten "
        f"automatically.",
        HUMAN_REQUIRED, field_name="address_state", original_value=value)]


def _fmt_003(ctx: RecordContext) -> List[Finding]:
    """ZIP/state plausibility.

    REPORTS a disagreement. It does NOT correct one: a ZIP-to-state table would
    let a typo in a ZIP rewrite the state, or vice versa, and there is no basis
    in the data for deciding which of the two is wrong.

    The prefix table is the 1.0.0 table unless the RUN resolved FMT-003 to the
    proposed 1.1.0 variant (`resolve_fmt_003_version`, inert by default) and
    said so in `ctx.dataset[RULE_VERSIONS_KEY]`. See `_fmt_003_table`.
    """
    zip_value = ctx.get("address_postalCode")
    state = ctx.get("address_state").upper()
    if not zip_value or not state or state not in USPS_STATES:
        return []
    digits = zip_value.split("-")[0].strip()
    if not digits.isdigit():
        return []
    prefix = int(digits.zfill(5)[:3])
    expected = _fmt_003_table(ctx).get(prefix)
    if expected is None or state in expected:
        return []
    return [Finding(
        "FMT-003", "ZIP_STATE_MISMATCH", MEDIUM,
        f"ZIP {zip_value} has a 3-digit prefix normally allocated to "
        f"{'/'.join(sorted(expected))}, but the record states {state}. Both "
        f"values are preserved — nothing in the record establishes which of the "
        f"two is wrong, and inferring one from the other would fabricate an "
        f"address.",
        HUMAN_REQUIRED, field_name="address_postalCode",
        original_value=f"{zip_value} / {state}")]


def _fmt_004(ctx: RecordContext) -> List[Finding]:
    findings: List[Finding] = []
    for name in ("address_line", "address_text", "address_city", "name"):
        raw = ctx.values.get(name) or ""
        if "\t" in raw:
            findings.append(Finding(
                "FMT-004", "EMBEDDED_TAB", LOW,
                f"{name} contains an embedded TAB. Whitespace normalisation is "
                f"deterministic and non-substantive.",
                AUTO_SAFE, field_name=name, original_value=raw,
                suggested_value=re.sub(r"\s+", " ", raw).strip(),
                suggested_source="WHITESPACE_NORMALISE",
                suggested_confidence="HIGH"))
    return findings


def _fmt_005(ctx: RecordContext) -> List[Finding]:
    value = ctx.get("contact_phone")
    if not value:
        return []
    digits = re.sub(r"\D", "", value)
    if len(digits) >= 10:
        return []
    return [Finding(
        "FMT-005", "CONTACT_PHONE_FRAGMENT", INFO,
        f"Contact phone {value!r} holds {len(digits)} digits — too few for a "
        f"complete number. Preserved as delivered; a partial number is never "
        f"reconstructed.",
        NO_CORRECTION, field_name="contact_phone", original_value=value)]


def _fmt_007(ctx: RecordContext) -> List[Finding]:
    """Organisation phone completeness. The exact counterpart of FMT-005.

    `contact_phone` has had a digit-count observation since 1.0.0; the
    organisation's own `phone` had none, so a fragment in one field was recorded
    and the identical fragment in the other was not. The delivery populates
    `phone` on 84 of 23,566 records, which is why the omission never surfaced.

    This OBSERVES and never repairs: a partial number is preserved exactly as
    delivered, the finding is INFORMATIONAL, and it carries NO_CORRECTION. It
    says nothing about the organisation — only that the delivered value is too
    short to be a complete number.
    """
    value = ctx.get("phone")
    if not value:
        return []
    digits = re.sub(r"\D", "", value)
    if len(digits) >= 10:
        return []
    return [Finding(
        "FMT-007", "ORG_PHONE_FRAGMENT", INFO,
        f"Organisation phone {value!r} holds {len(digits)} digits — too few for "
        f"a complete number. Preserved as delivered; a partial number is never "
        f"reconstructed.",
        NO_CORRECTION, field_name="phone", original_value=value)]


def _fmt_006(ctx: RecordContext) -> List[Finding]:
    value = ctx.get("contact_email")
    if not value or re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", value):
        return []
    return [Finding(
        "FMT-006", "CONTACT_EMAIL_MALFORMED", LOW,
        f"Contact email {value!r} is not a well-formed address. Preserved.",
        NO_CORRECTION, field_name="contact_email", original_value=value)]


# ── CON — content ────────────────────────────────────────────────────────────

def _con_001(ctx: RecordContext) -> List[Finding]:
    return []  # `domains` is constant 'RCE'; nothing per-record to report.


def _con_002(ctx: RecordContext) -> List[Finding]:
    value = ctx.get("purposesofuse")
    if not value:
        return [Finding(
            "CON-002", "MISSING_PURPOSES_OF_USE", INFO,
            "No Exchange Purpose supplied (412 of 23,566 records in the "
            "profiled delivery). No business requirement establishing it as "
            "mandatory is in DocuAction's possession, so this is "
            "INFORMATIONAL. Exchange Purpose is never inferred, and never "
            "derived from Medicare data.",
            NO_CORRECTION, field_name="purposesofuse")]
    findings: List[Finding] = []
    for token in (t.strip() for t in value.split(",")):
        if token in SUSPECTED_PURPOSE_VARIANTS:
            findings.append(Finding(
                "CON-002", "PURPOSE_TOKEN_VARIANT", INFO,
                f"Exchange Purpose token {token!r} resembles "
                f"{SUSPECTED_PURPOSE_VARIANTS[token]!r}, which is far more "
                f"common in the delivery. REPORTED, not merged: treating them "
                f"as equivalent would assert a mapping the RCE has not stated.",
                NO_CORRECTION, field_name="purposesofuse", original_value=token,
                suggested_value=SUSPECTED_PURPOSE_VARIANTS[token],
                suggested_source="OBSERVED_FREQUENCY",
                suggested_confidence="LOW"))
    return findings


def _con_003(ctx: RecordContext) -> List[Finding]:
    """`active` — delivered "0"/"1", accepted also as the spreadsheet
    round-trip "0.0"/"1.0" (normalised, raw kept). Empty or anything else
    HOLDS the record: an activity flag is never guessed."""
    value = ctx.get("active")
    norm = normalize_active(value)
    if norm == "":
        return [Finding(
            "CON-003", "MISSING_ACTIVE_VALUE", HIGH,
            "active is empty. Every delivered record so far carried 0 or 1; an "
            "empty flag is neither, and the record is held rather than assumed "
            "active.",
            HUMAN_REQUIRED, field_name="active", original_value=value)]
    if norm.startswith("UNSUPPORTED:"):
        return [Finding(
            "CON-003", "UNSUPPORTED_ACTIVE_VALUE", HIGH,
            f"active={value!r} is outside the supported forms "
            f"{list(OBSERVED_ACTIVE_VALUES)} (and their 0.0/1.0 round-trip "
            f"forms). Held for a human; not normalised.",
            HUMAN_REQUIRED, field_name="active", original_value=value)]
    findings: List[Finding] = []
    if value not in OBSERVED_ACTIVE_VALUES:
        findings.append(Finding(
            "CON-003", "ACTIVE_FORMAT_NORMALIZED", INFO,
            f"active={value!r} is a numeric round-trip of {norm!r}; curated as "
            f"{norm!r} with the delivered value preserved in Area 1.",
            NO_CORRECTION, field_name="active", original_value=value,
            suggested_value=norm, suggested_source="FORMAT_NORMALIZATION",
            suggested_confidence="HIGH"))
    if norm == "0":
        findings.append(Finding(
            "CON-003", "INACTIVE_RECORD", INFO,
            "The record is marked inactive (active=0). A legitimate, reportable "
            "state — the entity is promoted with operational_status='inactive' "
            "and is never dropped.",
            NO_CORRECTION, field_name="active", original_value=value))
    return findings


def _con_004(ctx: RecordContext) -> List[Finding]:
    """organizationNodeType must never be read as hierarchy.

    Fires when the field is present, purely to put the distinction on the
    record. The rule exists because the failure it guards against is silent: a
    system that read `initiating-node` as a TEFCA class would reorganise the
    hierarchy without any error appearing anywhere.

    1.3.0: the September snapshot widened the vocabulary to initiating-node /
    no-node / passthrough-node. A value outside it holds the record.
    """
    node = ctx.get("organizationNodeType")
    if not node:
        return []
    if node not in ORG_NODE_TYPE_VOCABULARY:
        return [Finding(
            "CON-004", "UNKNOWN_ORG_NODE_TYPE", HIGH,
            f"organizationNodeType={node!r} is outside the supported vocabulary "
            f"{list(ORG_NODE_TYPE_VOCABULARY)}. Held for a human; the value is "
            f"kept verbatim and never mapped.",
            HUMAN_REQUIRED, field_name="organizationNodeType", original_value=node)]
    return [Finding(
        "CON-004", "NODE_TYPE_IS_NOT_HIERARCHY", INFO,
        f"organizationNodeType={node!r} describes TECHNICAL EXCHANGE BEHAVIOUR. "
        f"It is recorded on the entity and is never used to derive the TEFCA "
        f"class, which comes exclusively from sequoiaorgtype "
        f"({ctx.get('sequoiaorgtype')!r}).",
        NO_CORRECTION, field_name="organizationNodeType", original_value=node)]


def _con_005(ctx: RecordContext) -> List[Finding]:
    value = ctx.get("address_text")
    if value and value.lower() in ("primary", "secondary", "billing", "mailing"):
        return [Finding(
            "CON-005", "ADDRESS_TEXT_IS_A_LABEL", INFO,
            f"address_text holds the label {value!r} rather than an address — "
            f"the pattern on 17,717 of 23,566 records (75.18%). The address of "
            f"record is built from the component fields instead; parsing this "
            f"as an address would fabricate one.",
            NO_CORRECTION, field_name="address_text", original_value=value)]
    return []


# ── INT — referential integrity ──────────────────────────────────────────────

def _int_001(ctx: RecordContext) -> List[Finding]:
    if ctx.get("orgManagingOrg"):
        return []
    return [Finding(
        "INT-001", "MISSING_ORG_MANAGING_ORG", HIGH,
        "No orgManagingOrg. QHIN attribution is missing, so the entity cannot "
        "be placed under a QHIN.",
        NO_CORRECTION, field_name="orgManagingOrg")]


def _int_002(ctx: RecordContext) -> List[Finding]:
    value = ctx.get("partOf")
    if not value:
        return [Finding(
            "INT-002", "MISSING_PART_OF", HIGH,
            "No partOf. Every record in the profiled delivery carried one.",
            NO_CORRECTION, field_name="partOf")]
    known_ids = ctx.dataset.get("known_source_ids") or set()
    qhin_oids = ctx.dataset.get("qhin_oids") or set()
    registry_oids = ctx.dataset.get("registry_oids") or set()
    if value in known_ids or value in qhin_oids:
        return []
    if value in registry_oids:
        # 1.3.0: the parent is a registry entity from an EARLIER delivery.
        # Legitimate — a monthly file need not repeat every parent — but the
        # edge will be made against a record this file did not deliver.
        return [Finding(
            "INT-002", "PART_OF_RESOLVED_IN_REGISTRY", INFO,
            f"partOf {value!r} is not a record in this delivery; it resolves to "
            f"an entity already in the registry from an earlier delivery.",
            NO_CORRECTION, field_name="partOf", original_value=value)]
    return [Finding(
        "INT-002", "PART_OF_UNRESOLVED", MEDIUM,
        f"partOf {value!r} does not resolve to any record in this delivery, to "
        f"the registry, nor to a QHIN named in orgManagingOrg. The parent may "
        f"legitimately sit outside the delivered scope; recorded for analyst "
        f"determination rather than treated as a broken hierarchy.",
        HUMAN_REQUIRED, field_name="partOf", original_value=value)]


# ── 1.3.0 — September 2026 snapshot rules ────────────────────────────────────

CAT_PURPOSE = "PUR"
CAT_DOA = "DOA"
CAT_ACTIVITY = "ACT"


def _sch_003(ctx: RecordContext) -> List[Finding]:
    """The source `id` is the ONLY join key between deliveries. Two lines with
    the same id make every delta and every match a guess; CRITICAL, held."""
    value = ctx.get("id")
    dupes = ctx.dataset.get("source_id_duplicates") or {}
    if value and value in dupes:
        return [Finding(
            "SCH-003", "DUPLICATE_SOURCE_ID", CRITICAL,
            f"id {value!r} appears on {dupes[value]} lines of this delivery. The "
            f"id is the 1:1 matching key across monthly files; neither line can "
            f"be matched, compared or promoted until a human says which is the "
            f"entity.",
            HUMAN_REQUIRED, field_name="id", original_value=value)]
    return []


def _so_002(ctx: RecordContext) -> List[Finding]:
    """SO-2: a payer organisation carries its NAIC company code.

    Applies ONLY where hl7orgrole says payer. NAIC is a TEXT code: a delivered
    leading zero is preserved, a float artefact ("4918.0") is normalised with
    the raw value kept. Never sourced from anywhere but the delivery.
    """
    role = (ctx.get("hl7orgrole") or "").strip().lower()
    info = normalize_naic(ctx.get("NAIC"))
    if role != "payer":
        if info["raw"]:
            return [Finding(
                "SO-002", "NAIC_ON_NON_PAYER", INFO,
                f"NAIC {info['raw']!r} delivered on hl7orgrole={role!r}. Kept in "
                f"rce_attributes; SO-2 makes no requirement of it.",
                NO_CORRECTION, field_name="NAIC", original_value=info["raw"])]
        return []
    if not info["raw"]:
        return [Finding(
            "SO-002", "MISSING_NAIC_FOR_PAYER", HIGH,
            "hl7orgrole=payer with no NAIC company code (SO-2). Held: the code "
            "is not looked up or inferred.",
            HUMAN_REQUIRED, field_name="NAIC")]
    findings: List[Finding] = []
    if info["format"] == "float_artifact":
        findings.append(Finding(
            "SO-002", "NAIC_FLOAT_ARTIFACT", INFO,
            f"NAIC delivered as {info['raw']!r}; curated as the text code "
            f"{info['normalized']!r} with the raw value preserved.",
            NO_CORRECTION, field_name="NAIC", original_value=info["raw"],
            suggested_value=info["normalized"], suggested_source="FORMAT_NORMALIZATION",
            suggested_confidence="HIGH"))
    if not info["valid"]:
        findings.append(Finding(
            "SO-002", "NAIC_FORMAT_INVALID", MEDIUM,
            f"NAIC {info['raw']!r} is not a 4–5 digit company code.",
            HUMAN_REQUIRED, field_name="NAIC", original_value=info["raw"]))
    return findings


def _pur_001(ctx: RecordContext) -> List[Finding]:
    """Every Exchange Purpose token is in the supported vocabulary."""
    value = ctx.get("purposesofuse")
    if not value:
        return []
    info = classify_purpose_tokens(value)
    if not info["unknown"]:
        return []
    return [Finding(
        "PUR-001", "UNKNOWN_PURPOSE_TOKEN", HIGH,
        f"Exchange Purpose token(s) {info['unknown']} are outside the supported "
        f"vocabulary of {len(PURPOSE_VOCABULARY)} codes. Held; a token is never "
        f"dropped, mapped or guessed.",
        HUMAN_REQUIRED, field_name="purposesofuse",
        original_value=",".join(info["unknown"]))]


def _pur_002(ctx: RecordContext) -> List[Finding]:
    """The list itself is well-formed (no empty tokens, no dangling separator).
    Reports normalisation when the delivered separator form differs from the
    canonical comma list."""
    value = ctx.get("purposesofuse")
    if not value:
        return []
    info = classify_purpose_tokens(value)
    findings: List[Finding] = []
    if info["malformed"]:
        findings.append(Finding(
            "PUR-002", "MALFORMED_PURPOSE_LIST", MEDIUM,
            f"purposesofuse {value!r} has an empty token or a dangling separator.",
            HUMAN_REQUIRED, field_name="purposesofuse", original_value=value))
    canonical = ",".join(info["tokens"])
    if not info["malformed"] and canonical != value.strip():
        findings.append(Finding(
            "PUR-002", "PURPOSE_LIST_NORMALIZED", INFO,
            f"purposesofuse curated as {canonical!r} (separator/whitespace/"
            f"duplicate normalisation); delivered form preserved in Area 1.",
            NO_CORRECTION, field_name="purposesofuse", original_value=value,
            suggested_value=canonical, suggested_source="FORMAT_NORMALIZATION",
            suggested_confidence="HIGH"))
    return findings


def _doa_001(ctx: RecordContext) -> List[Finding]:
    """Each delegated-authority reference is an OID by syntax."""
    value = ctx.get("doa")
    if not value:
        return []
    bad = [t for t in split_doa_references(value) if not is_oid_syntax(t)]
    if not bad:
        return []
    return [Finding(
        "DOA-001", "DOA_NOT_AN_OID", MEDIUM,
        f"doa reference(s) {bad} are not dotted-decimal OIDs.",
        HUMAN_REQUIRED, field_name="doa", original_value=value)]


def _doa_002(ctx: RecordContext) -> List[Finding]:
    """Each syntactically valid DOA reference resolves inside the TEFCA
    namespace: a record of this delivery, a registry entity, or a QHIN.
    Otherwise it is an EXTERNAL reference the pipeline cannot verify."""
    value = ctx.get("doa")
    if not value:
        return []
    known = ctx.dataset.get("known_source_ids") or set()
    registry = ctx.dataset.get("registry_oids") or set()
    qhins = ctx.dataset.get("qhin_oids") or set()
    external = [t for t in split_doa_references(value)
                if is_oid_syntax(t) and t not in known and t not in registry
                and t not in qhins]
    if not external:
        return []
    return [Finding(
        "DOA-002", "EXTERNAL_REFERENCE_UNVERIFIED", MEDIUM,
        f"doa reference(s) {external} do not resolve to any TEFCA record, "
        f"registry entity or QHIN. Recorded as an external reference for "
        f"analyst determination; never treated as a relationship.",
        HUMAN_REQUIRED, field_name="doa", original_value=value)]


def _act_001(ctx: RecordContext) -> List[Finding]:
    """A record first seen in this delivery that is already inactive. A
    legitimate state (23 of 1,035 September new entrants), but one an analyst
    should confirm before it enters the ARC population as history-less."""
    if normalize_active(ctx.get("active")) != "0":
        return []
    new_ids = ctx.dataset.get("new_entrant_ids")
    if not new_ids or ctx.get("id") not in new_ids:
        return []
    return [Finding(
        "ACT-001", "INACTIVE_NEW_ENTRANT", HIGH,
        "First delivery of this id and already active=0. Held for analyst "
        "confirmation: the record has no prior presence to have been "
        "deactivated from.",
        HUMAN_REQUIRED, field_name="active", original_value=ctx.get("active"))]


def _int_003(ctx: RecordContext) -> List[Finding]:
    """A Subparticipant whose technical parent is a QHIN rather than a Participant.

    Observed on 15 records. The TEFCA hierarchy runs QHIN → Participant →
    Subparticipant, so this shape skips a level in the *technical* parenting
    carried by the directory. The delivery does not carry the agreements, so
    this shape alone does not prove an invalid agreement chain (1.1.0 wording;
    the condition, severity and disposition are unchanged from 1.0.0).
    """
    if ctx.get("sequoiaorgtype") != "Subparticipant":
        return []
    part_of = ctx.get("partOf")
    if not part_of or part_of != ctx.get("orgManagingOrg"):
        return []
    return [Finding(
        "INT-003", "SUBPARTICIPANT_PARENTED_TO_QHIN", MEDIUM,
        f"A Subparticipant whose partOf equals its orgManagingOrg ({part_of}), "
        f"i.e. technically parented directly to a QHIN rather than to a "
        f"Participant. Direct technical parenting to a QHIN does not by itself "
        f"prove an invalid agreement chain: the directory does not carry the "
        f"Participant/Subparticipant agreements. Observed on 15 records in the "
        f"profiled delivery. Recorded for analyst determination; the hierarchy "
        f"is not rewritten.",
        HUMAN_REQUIRED, field_name="partOf", original_value=part_of)]


# ── BUS — TEFCA / business ───────────────────────────────────────────────────

def _bus_001(ctx: RecordContext) -> List[Finding]:
    """Non-provider organisations and Medicare relevance.

    Records the signal ONLY. It can relax a Medicare obligation downstream; it
    can never impose one, because hl7orgrole is populated on 0.25% of records
    and a field that sparse must not create requirements.
    """
    role = ctx.get("hl7orgrole")
    if role and role in NON_PROVIDER_HL7_ROLES:
        return [Finding(
            "BUS-001", "NON_PROVIDER_ORGANISATION", INFO,
            f"hl7orgrole={role!r} indicates a non-provider organisation. Used "
            f"only to relax Medicare applicability in D2 — never to impose it.",
            NO_CORRECTION, field_name="hl7orgrole", original_value=role)]
    return []


def _bus_002(ctx: RecordContext) -> List[Finding]:
    name = ctx.get("name")
    if not name or not _TEST_NAME_PATTERN.search(name):
        return []
    return [Finding(
        "BUS-002", "TEST_RECORD_SUSPECTED", MEDIUM,
        f"Organisation name {name!r} matches a test-artefact pattern. Flagged "
        f"for analyst determination and promoted with is_test_record=true. The "
        f"record is NEVER dropped — a real organisation may legitimately carry "
        f"'Test' in its name, and deleting on a substring is exactly the silent "
        f"loss this pipeline exists to prevent.",
        HUMAN_REQUIRED, field_name="name", original_value=name)]


def _bus_003(ctx: RecordContext) -> List[Finding]:
    """A Participant whose partOf repeats its QHIN. The NORMAL shape here.

    Reported at INFORMATIONAL so the promotion decision — emit one QHIN edge,
    not two — is visible in the ledger rather than buried in code.
    """
    if ctx.get("sequoiaorgtype") != "Participant":
        return []
    if ctx.get("partOf") != ctx.get("orgManagingOrg"):
        return []
    return [Finding(
        "BUS-003", "PARTICIPANT_PARENT_IS_QHIN", INFO,
        "A Participant whose partOf equals its orgManagingOrg — the shape on "
        "all 11,077 Participants in the profiled delivery. One managed_by_qhin "
        "edge is created; no second sub_participant_of edge is emitted, because "
        "both fields express the same fact and two edges would double-count it.",
        NO_CORRECTION, field_name="partOf", original_value=ctx.get("partOf"))]


# ── applicability predicates (issue-history slice: 8 rules) ──────────────────
#
# Each predicate answers "could this rule have said anything about this
# record?" and must be True whenever the rule's `evaluate` can return a
# finding. They are deliberately conservative where a rule fires on an EMPTY
# value (NPI-001, INT-001, INT-002 report absence as a finding, so they apply
# to every record, parsed or not). NPI-004 and NPI-003 apply only on the shapes
# their rules evaluate: a 9-character value is NOT a pass for NPI-004, it is
# not applicable ("format was not evaluated because the length is wrong").

def _applies_every_record(ctx: RecordContext) -> bool:
    return True


def _applies_npi_present(ctx: RecordContext) -> bool:
    return bool(ctx.get("NPI"))


def _applies_npi_format(ctx: RecordContext) -> bool:
    value = ctx.get("NPI")
    return bool(value) and "," not in value and len(value) == 10


def _applies_npi_checksum(ctx: RecordContext) -> bool:
    value = ctx.get("NPI")
    return bool(value) and bool(NPI_FORMAT.match(value))


def _applies_subparticipant_with_parent(ctx: RecordContext) -> bool:
    return ctx.get("sequoiaorgtype") == "Subparticipant" and bool(ctx.get("partOf"))


def _applies_participant(ctx: RecordContext) -> bool:
    return ctx.get("sequoiaorgtype") == "Participant"


# ── the rule set ─────────────────────────────────────────────────────────────

RULES: Tuple[Rule, ...] = (
    Rule("SCH-001", CAT_SCHEMA, "1.0.0",
         "Field count matches the delivered schema", _sch_001, CRITICAL),
    Rule("SCH-002", CAT_SCHEMA, "1.0.0",
         "Columns delivered entirely empty (dataset-level)", _sch_002, INFO),
    Rule("ID-001", CAT_IDENTIFIER, "1.0.0",
         "Source `id` present", _id_001, CRITICAL),
    Rule("ID-002", CAT_IDENTIFIER, "1.0.0", "HCID present", _id_002, INFO),
    Rule("ID-003", CAT_IDENTIFIER, "1.0.0", "HCID unique", _id_003, MEDIUM),
    Rule("ID-004", CAT_IDENTIFIER, "1.0.0", "AAID present", _id_004, INFO),
    Rule("ID-005", CAT_IDENTIFIER, "1.0.0", "TEFCAID present", _id_005, HIGH),
    Rule("ID-006", CAT_IDENTIFIER, "1.0.0",
         "TEFCAID shared across records", _id_006, INFO),
    Rule("NPI-001", CAT_NPI, "1.4.0", "NPI supplied (required by profile role "
         "or by BR-NPI-TRTMNT-001 T-TRTMNT purpose; six applicability cases; else recorded)", _npi_001,
         INFO, applies=_applies_every_record),
    Rule("NPI-002", CAT_NPI, "1.2.0", "NPI length (and single value)", _npi_002,
         HIGH, applies=_applies_npi_present, requires_fields=("NPI",)),
    Rule("NPI-004", CAT_NPI, "1.2.0", "NPI numeric format", _npi_004, HIGH,
         applies=_applies_npi_format, requires_fields=("NPI",)),
    Rule("NPI-003", CAT_NPI, "1.2.0", "NPI check digit (Luhn 80840)", _npi_003,
         HIGH, applies=_applies_npi_checksum, requires_fields=("NPI",)),
    Rule("REQ-001", CAT_REQUIRED, "1.0.0",
         "sequoiaorgtype present and known", _req_001, CRITICAL),
    Rule("REQ-002", CAT_REQUIRED, "1.0.0", "Name present", _req_002, CRITICAL),
    Rule("REQ-003", CAT_REQUIRED, "1.0.0",
         "Address components present", _req_003, MEDIUM),
    Rule("FMT-001", CAT_FORMAT, "1.0.0",
         "ZIP leading zero preserved", _fmt_001, LOW),
    Rule("FMT-002", CAT_FORMAT, "1.0.0", "State is a USPS code", _fmt_002, MEDIUM),
    Rule("FMT-003", CAT_FORMAT, "1.0.0", "ZIP/state consistency", _fmt_003, MEDIUM),
    Rule("FMT-004", CAT_FORMAT, "1.0.0", "No embedded tabs", _fmt_004, LOW),
    Rule("FMT-005", CAT_FORMAT, "1.0.0",
         "Contact phone complete", _fmt_005, INFO),
    Rule("FMT-006", CAT_FORMAT, "1.0.0",
         "Contact email well-formed", _fmt_006, LOW),
    Rule("FMT-007", CAT_FORMAT, "1.0.0",
         "Organisation phone complete", _fmt_007, INFO),
    Rule("CON-001", CAT_CONTENT, "1.0.0", "domains value", _con_001, INFO),
    Rule("CON-002", CAT_CONTENT, "1.0.0",
         "Exchange Purpose present and canonical", _con_002, INFO),
    Rule("CON-003", CAT_CONTENT, "1.3.0", "active flag (0/1, 0.0/1.0 normalised)",
         _con_003, INFO),
    Rule("CON-004", CAT_CONTENT, "1.3.0",
         "organizationNodeType vocabulary; never hierarchy", _con_004, INFO),
    Rule("CON-005", CAT_CONTENT, "1.0.0",
         "address_text is a label, not an address", _con_005, INFO),
    Rule("INT-001", CAT_INTEGRITY, "1.0.0",
         "orgManagingOrg present", _int_001, HIGH,
         applies=_applies_every_record),
    Rule("INT-002", CAT_INTEGRITY, "1.3.0",
         "partOf resolves (delivery, registry or QHIN)", _int_002, MEDIUM,
         applies=_applies_every_record,
         requires_dataset=("known_source_ids", "qhin_oids", "registry_oids")),
    Rule("INT-003", CAT_INTEGRITY, "1.1.0",
         "Subparticipant technically parented to a QHIN (observation)", _int_003, MEDIUM,
         applies=_applies_subparticipant_with_parent,
         requires_fields=("partOf",)),
    Rule("BUS-001", CAT_BUSINESS, "1.0.0",
         "Non-provider organisation signal", _bus_001, INFO),
    Rule("BUS-002", CAT_BUSINESS, "1.0.0",
         "Test-artefact detection", _bus_002, MEDIUM),
    Rule("BUS-003", CAT_BUSINESS, "1.0.0",
         "Participant parent is its QHIN", _bus_003, INFO,
         applies=_applies_participant),
    # ── 1.3.0 September 2026 snapshot ──
    Rule("SCH-003", CAT_SCHEMA, "1.3.0",
         "Source `id` unique within the delivery (1:1 join key)", _sch_003, CRITICAL),
    Rule("SO-002", CAT_BUSINESS, "1.3.0",
         "SO-2: payer carries a NAIC company code (text, format checked)", _so_002, HIGH),
    Rule("PUR-001", CAT_PURPOSE, "1.3.0",
         "Exchange Purpose tokens in supported vocabulary", _pur_001, HIGH),
    Rule("PUR-002", CAT_PURPOSE, "1.3.0",
         "Exchange Purpose list well-formed / normalised", _pur_002, MEDIUM),
    Rule("DOA-001", CAT_DOA, "1.3.0",
         "Delegated-authority reference is an OID", _doa_001, MEDIUM),
    Rule("DOA-002", CAT_DOA, "1.3.0",
         "Delegated-authority reference resolves in the TEFCA namespace", _doa_002, MEDIUM),
    Rule("ACT-001", CAT_ACTIVITY, "1.4.0",
         "Inactive new entrant confirmed by an analyst", _act_001, HIGH),
)

#: Rules that are NOT executed by the quality engine. Their findings are
#: written by promotion (NPI-008) and by verification (NPI-005/006/009) into the
#: same `rce_issues` ledger, and the ledger needs their id, version and severity
#: from one place. `stage` says which stage writes them.
NON_QUALITY_RULES: Tuple[Rule, ...] = (
    Rule("NPI-005", CAT_NPI, "1.2.0", "NPI not found in NPPES",
         _not_a_quality_rule, MEDIUM, stage="VERIFICATION"),
    Rule("NPI-006", CAT_NPI, "1.2.0", "NPI deactivated in NPPES",
         _not_a_quality_rule, HIGH, stage="VERIFICATION"),
    Rule("NPI-008", CAT_NPI, "1.2.0",
         "Delivered identifier differs from the registered value",
         _not_a_quality_rule, HIGH, stage="PROMOTION"),
    Rule("NPI-009", CAT_NPI, "1.2.0", "NPI verification source unavailable",
         _not_a_quality_rule, INFO, stage="VERIFICATION"),
    # 1.7.0: candidate match in the GSA public SAM exclusions extract
    # (supplementary screen). A CANDIDATE awaiting analyst determination —
    # never a confirmed exclusion; a non-match is never exclusion clearance.
    Rule("EXC-001", CAT_EXCLUSION, "1.0.0",
         "SAM public-extract exclusion candidate (supplementary screen)",
         _not_a_quality_rule, HIGH, stage="VERIFICATION"),
)

#: Every rule the ledger can name: executed and metadata-only.
ALL_RULES: Tuple[Rule, ...] = RULES + NON_QUALITY_RULES

RULE_BY_ID: Dict[str, Rule] = {rule.rule_id: rule for rule in ALL_RULES}

#: issue_type -> (rule_id, severity, correction_authority) for findings written
#: outside the quality engine. One vocabulary, declared once.
NON_QUALITY_ISSUE_TYPES: Dict[str, Tuple[str, str, str]] = {
    "NPI_NOT_FOUND": ("NPI-005", MEDIUM, HUMAN_REQUIRED),
    # QA_REQUIRED (2026-09-18, pre-merge review Decision 2): NPI_DEACTIVATED is
    # written ONLY by a post-promotion verification cycle (never pre-promotion
    # — see verification_findings.py's own docstring), so raising its
    # authority here cannot affect any pre-promotion path. A confirmed
    # deactivation is one of the three named BLOCKING triggers; QA_REQUIRED
    # gives it curation.transition_issue's existing independent-QA gate for
    # free, with no new gate to write or trust.
    "NPI_DEACTIVATED": ("NPI-006", HIGH, QA_REQUIRED),
    "NPI_EXISTING_VALUE_CONFLICT": ("NPI-008", HIGH, HUMAN_REQUIRED),
    "IDENTIFIER_EXISTING_VALUE_CONFLICT": ("NPI-008", HIGH, HUMAN_REQUIRED),
    "NPI_VERIFICATION_UNAVAILABLE": ("NPI-009", INFO, NO_CORRECTION),
    # 1.7.0: HUMAN_REQUIRED, not QA_REQUIRED — a candidate is an UNCONFIRMED
    # potential match; the determination (confirm / rule out) is the analyst's,
    # and nothing may auto-apply it. HIGH because an unresolved potential
    # exclusion must block clearance the same way an unresolved identifier
    # conflict does (it joins the existing open-HIGH/CRITICAL gate unchanged).
    "SAM_EXTRACT_CANDIDATE": ("EXC-001", HIGH, HUMAN_REQUIRED),
    # Added 2026-09-18, pre-merge review Decision 2. Distinct issue_type
    # strings from the pre-promotion identifier-conflict types above, so a
    # query can always tell which regime wrote a given row; QA_REQUIRED for
    # the same reason as NPI_DEACTIVATED. Written only by
    # `post_promotion_verification.py`, only against an ALREADY-promoted
    # record (`canonical_entity_id` set) — never by promotion's own drain.
    "INVALID_ACTIVE_IDENTIFIER": ("NPI-003", HIGH, QA_REQUIRED),
    "MATERIAL_IDENTIFIER_CONFLICT": ("NPI-008", HIGH, QA_REQUIRED),
}

#: Rules whose findings may ever be applied without a human. Enforced in
#: `curation.py`; listed here so the set is reviewable in one place.
AUTO_SAFE_RULES = frozenset({"FMT-001", "FMT-002", "FMT-004"})

#: Rules whose findings never take a corrected value, whatever correction
#: authority the finding carries. The finding is still raised for a person to
#: review (its authority is unchanged, so it still opens a review case); what
#: is removed is "Correct with value". Enforced in `curation`, which also tells
#: the exception ledger so the UI does not offer it.
#:
#: FMT-003 (owner decision 2026-11-19): a ZIP/state mismatch cannot say which
#: of the two fields is wrong, and the value it stores is the PAIR
#: "<zip> / <state>", which is the value of neither column.
NON_CORRECTABLE_RULES = frozenset({"FMT-003"})



class DuplicateRuleId(RuntimeError):
    """Two rules claim the same rule_id. Raised at import, never at run time."""


def _assert_rule_ids_unique() -> None:
    """Refuse to load a rule set containing a duplicate rule_id.

    WHY THIS IS AN IMPORT-TIME FAILURE AND NOT A WARNING
    ────────────────────────────────────────────────────
    `RULE_BY_ID` is a dict comprehension over `RULES`, so a duplicate id is
    silently deduplicated with last-definition-wins — while `quality_engine`
    iterates `RULES` itself and would execute BOTH. The three consequences
    compound, and none of them announces itself as a duplicate:

      * both rules run over all 23,566 records, doubling the work
      * `per_rule_evaluated` / `per_rule_issues` are keyed by rule_id, so the
        two rules' counters MERGE and the execution history becomes unreadable
      * every issue from either rule is stamped with the LATER rule's severity,
        because `_issue_row` resolves severity through `RULE_BY_ID`

    The run then dies at `db.commit()` on `uq_rce_rule_exec_run_rule`, after the
    full pass has completed — an expensive, late failure whose message says
    nothing about rule ids. Failing at import turns that into a one-line error
    before anything runs.

    NOTE FOR WHOEVER ADDS THE NEXT RULE: FMT-005, FMT-006 and FMT-007 are
    ALREADY TAKEN ("Contact phone complete", "Contact email well-formed",
    "Organisation phone complete"). Ask `next_available_rule_ids()` rather than
    reading this line — it is derived, this note is not.
    """
    seen: Dict[str, int] = {}
    for rule in RULES + NON_QUALITY_RULES:
        seen[rule.rule_id] = seen.get(rule.rule_id, 0) + 1
    duplicates = sorted(rid for rid, n in seen.items() if n > 1)
    if duplicates:
        raise DuplicateRuleId(
            f"duplicate rule_id in RULES: {duplicates}. Each rule_id must appear "
            f"exactly once; a duplicate is silently deduplicated by RULE_BY_ID "
            f"but executed twice by quality_engine. Next free ids: "
            f"{next_available_rule_ids()}")


def next_available_rule_ids() -> Dict[str, str]:
    """The next unused id per category prefix. Derived, never hand-maintained."""
    highest: Dict[str, int] = {}
    for rule in RULES + NON_QUALITY_RULES:
        prefix, _, number = rule.rule_id.rpartition("-")
        if prefix and number.isdigit():
            highest[prefix] = max(highest.get(prefix, 0), int(number))
    return {prefix: f"{prefix}-{n + 1:03d}" for prefix, n in sorted(highest.items())}


_assert_rule_ids_unique()


def rule_config_hash(versions: Optional[Mapping[str, str]] = None) -> str:
    """SHA-256 over the rule set's identity, versions and effective severities.

    Recorded on every ingestion run. Two runs with different hashes produced
    their issue counts under different configurations, which is the difference
    between "the data changed" and "we changed the rules".

    `versions` is the run's resolved per-rule version map (`run_rule_versions`),
    for a run in which a rule ran as an effective-dated variant. A rule absent
    from it hashes at its registry version, so `rule_config_hash()` and
    `rule_config_hash({})` are the registry's own hash.
    """
    versions = versions or {}
    payload = json.dumps(
        [{"rule_id": r.rule_id, "version": versions.get(r.rule_id, r.version),
          "severity": r.severity(), "category": r.category} for r in RULES],
        sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def declaration_hash(rule: "Rule") -> Optional[str]:
    """SHA-256 over what a rule REQUIRES (not what it concludes), or None.

    Deterministic: sorted keys, tuples as lists, no timestamps. None for an
    undeclared rule, so "no declaration" can never hash equal to a declaration.
    Rule id and version are deliberately outside the hash: comparability checks
    them separately and reports a distinct reason for each.
    """
    if not rule.declared:
        return None
    payload = json.dumps(
        {"rule_id": rule.rule_id,
         "requires_fields": list(rule.requires_fields),
         "requires_dataset": list(rule.requires_dataset),
         "scope": rule.scope,
         "external_sources": list(rule.external_sources)},
        sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


#: 3-digit ZIP prefix → states. Deliberately PARTIAL: only unambiguous
#: allocations are listed, and an unlisted prefix produces no finding. A
#: half-remembered table that fired false mismatches on valid addresses would be
#: worse than no check at all.
_ZIP3_TO_STATES: Dict[int, set] = {}


def _load_zip3() -> None:
    ranges = [
        ((0o0, 0), None),
    ]
    # (start, end, state) — contiguous, well-known allocations.
    table = [
        (10, 27, "MA"), (28, 29, "RI"), (30, 38, "NH"), (39, 49, "ME"),
        (50, 59, "VT"), (60, 69, "CT"), (70, 89, "NJ"),
        (100, 149, "NY"), (150, 196, "PA"), (197, 199, "DE"),
        (200, 205, "DC"), (206, 219, "MD"), (220, 246, "VA"),
        (247, 268, "WV"), (270, 289, "NC"), (290, 299, "SC"),
        (300, 319, "GA"), (320, 349, "FL"), (350, 369, "AL"),
        (370, 385, "TN"), (386, 397, "MS"), (400, 427, "KY"),
        (430, 459, "OH"), (460, 479, "IN"), (480, 499, "MI"),
        (500, 528, "IA"), (530, 549, "WI"), (550, 567, "MN"),
        (570, 577, "SD"), (580, 588, "ND"), (590, 599, "MT"),
        (600, 629, "IL"), (630, 658, "MO"), (660, 679, "KS"),
        (680, 693, "NE"), (700, 714, "LA"), (716, 729, "AR"),
        (730, 749, "OK"), (750, 799, "TX"), (800, 816, "CO"),
        (820, 831, "WY"), (832, 838, "ID"), (840, 847, "UT"),
        (850, 865, "AZ"), (870, 884, "NM"), (889, 898, "NV"),
        (900, 961, "CA"), (967, 968, "HI"), (970, 979, "OR"),
        (980, 994, "WA"), (995, 999, "AK"),
    ]
    for start, end, state in table:
        for prefix in range(start, end + 1):
            _ZIP3_TO_STATES.setdefault(prefix, set()).add(state)


_load_zip3()


# ── FMT-003 effective-dated variant (PROPOSED, INERT) ────────────────────────
#
# PROPOSED 2026-12-05, NOT APPROVED AND NOT ACTIVE. No approval reference
# exists yet; none is invented here. While `FMT_003_V1_1_EFFECTIVE` is None
# every run of every delivery evaluates FMT-003 exactly as 1.0.0 does: the
# registry entry, the table above and `rule_config_hash()` are unchanged.
#
# WHAT 1.1.0 IS: the 1.0.0 table with ONE entry changed, prefix 201 from DC to
# VA. 201 sat inside the 200-205 "DC" range, which reported valid Northern
# Virginia addresses (20152 Chantilly / VA) and accepted 20152 / DC. USPS DMM
# labeling list L002 (effective 2026-12-01) labels 201 "DULLES VA 201"; Census
# 2020 ZCTA-to-county relationships put all 45 ZCTAs of 201 in Virginia and none
# in DC. West Virginia is NOT admitted (ruling relayed 2026-12-05: Census ZCTA
# boundaries are not authoritative USPS assignments). Severity, authority,
# NON_CORRECTABLE_RULES, the B-bucket mapping and HELD logic are untouched.
#
# WHICH RUNS GET IT: decided once per run by `resolve_fmt_003_version`, from the
# DELIVERY'S PERIOD (its audited snapshot date), never from the day the run
# happens. This is deliberately NOT the NPI-001 doctrine (`assessment_date`: "a
# re-run of an old delivery is assessed as of today"): a ZIP table correction
# must not reach back into a delivery of an earlier period because someone
# re-ran it. A delivery whose snapshot date is absent or unaudited keeps 1.0.0.
#
# HOW IT IS ACTIVATED: by a reviewed one-line change to the constant below,
# carrying the owner's approval reference. It is a code constant and not an
# environment setting on purpose: the commit alone then decides behaviour, two
# environments at one commit cannot disagree, and removing a setting cannot
# silently move later re-runs back to 1.0.0.

FMT_003_RULE_ID = "FMT-003"
FMT_003_V1_0 = "1.0.0"
FMT_003_V1_1 = "1.1.0"
#: Closed set. Anything else is refused at run start (`validate_rule_versions`).
FMT_003_VERSIONS = frozenset({FMT_003_V1_0, FMT_003_V1_1})

#: First delivery period (snapshot date) evaluated under FMT-003 1.1.0.
#: None = the variant is inert. OWNER DECISION; see the comment block above.
FMT_003_V1_1_EFFECTIVE: Optional[date] = None

# The variant is expressed RELATIVE to a 1.0.0 registry entry: `run_rule_versions`
# reports only a difference from the registry, and `_fmt_003_table` selects the
# 1.1.0 table only when told so. A registry entry bumped to 1.1.0 would stamp
# 1.1.0 while evaluating the 1.0.0 table. Fail at import instead.
assert RULE_BY_ID[FMT_003_RULE_ID].version == FMT_003_V1_0, (
    "FMT-003's registry version must stay 1.0.0 while 1.1.0 is an effective-dated "
    "variant; see the comment block above before changing either")

#: Key of `RecordContext.dataset` carrying the run's resolved per-rule versions
#: ({rule_id: version}). Absent, or without a rule, means the registry version.
RULE_VERSIONS_KEY = "rule_versions"

#: The 1.1.0 table: built ONCE at import from the 1.0.0 table, read-only. The
#: 1.0.0 table is never modified, per run or otherwise.
_ZIP3_TO_STATES_V1_1: Mapping[int, frozenset] = MappingProxyType({
    **{prefix: frozenset(states) for prefix, states in _ZIP3_TO_STATES.items()},
    201: frozenset({"VA"}),
})

# Why FMT-003 resolved to the version it did. Recorded on the run.
FMT_003_REASON_NOT_ACTIVE = "no_effective_date"
FMT_003_REASON_SNAPSHOT_ABSENT = "snapshot_date_absent"
FMT_003_REASON_SNAPSHOT_UNAUDITED = "snapshot_date_unaudited"
FMT_003_REASON_SNAPSHOT_BEFORE = "snapshot_date_before_effective_date"
FMT_003_REASON_ASSESSMENT_BEFORE = "assessment_date_before_effective_date"
FMT_003_REASON_EFFECTIVE = "snapshot_and_assessment_on_or_after_effective_date"


@dataclass(frozen=True)
class Fmt003Resolution:
    """The FMT-003 version one run uses, and the facts that decided it."""

    version: str
    reason: str
    effective_date: Optional[date]
    snapshot_date: Optional[date]
    assessment_date: Optional[date]

    def as_dict(self) -> Dict[str, Any]:
        def iso(value: Optional[date]) -> Optional[str]:
            return value.isoformat() if value is not None else None
        return {"version": self.version, "reason": self.reason,
                "effective_date": iso(self.effective_date),
                "snapshot_date": iso(self.snapshot_date),
                "assessment_date": iso(self.assessment_date)}


_FROM_MODULE = object()


def resolve_fmt_003_version(*, snapshot_date: Optional[date],
                            assessment_date: Optional[date],
                            snapshot_audited: bool,
                            effective: Any = _FROM_MODULE) -> Fmt003Resolution:
    """Which FMT-003 version a run of one delivery uses. Pure.

    `snapshot_audited` has no default on purpose: a caller must say whether the
    snapshot date carries its audit fields. `effective` is for TESTS ONLY; the
    engine never passes it, so the module constant alone decides in production.

    1.1.0 only when ALL of these hold; otherwise 1.0.0, with the reason:
      * an effective date is set (`FMT_003_V1_1_EFFECTIVE`);
      * the delivery's snapshot date is known AND was recorded through the
        audited route (`snapshot_audited`) - an unknown period is never "new";
      * that snapshot date is on/after the effective date;
      * the run's assessment date is on/after the effective date, so a pinned
        as-of assessment of an earlier day also keeps the earlier rule.
    """
    if effective is _FROM_MODULE:
        effective = FMT_003_V1_1_EFFECTIVE

    def out(version: str, reason: str) -> Fmt003Resolution:
        return Fmt003Resolution(version, reason, effective, snapshot_date, assessment_date)

    if effective is None:
        return out(FMT_003_V1_0, FMT_003_REASON_NOT_ACTIVE)
    if snapshot_date is None:
        return out(FMT_003_V1_0, FMT_003_REASON_SNAPSHOT_ABSENT)
    if not snapshot_audited:
        return out(FMT_003_V1_0, FMT_003_REASON_SNAPSHOT_UNAUDITED)
    if snapshot_date < effective:
        return out(FMT_003_V1_0, FMT_003_REASON_SNAPSHOT_BEFORE)
    if assessment_date is None or assessment_date < effective:
        return out(FMT_003_V1_0, FMT_003_REASON_ASSESSMENT_BEFORE)
    return out(FMT_003_V1_1, FMT_003_REASON_EFFECTIVE)


def run_rule_versions(resolution: Fmt003Resolution) -> Dict[str, str]:
    """The run's per-rule version map: ONLY rules running as something other
    than their registry version. Empty for every run while the variant is
    inert, so such a run's stored versions and hash are the registry's."""
    registry = RULE_BY_ID[FMT_003_RULE_ID].version
    if resolution.version == registry:
        return {}
    return {FMT_003_RULE_ID: resolution.version}


def validate_rule_versions(versions: Mapping[str, str]) -> None:
    """Refuse a version map the rules cannot honour. Called ONCE at run start,
    outside the per-record try block: a rule that raised on a bad version would
    be swallowed there and the delivery would silently lose its findings."""
    for rule_id, version in versions.items():
        if rule_id != FMT_003_RULE_ID:
            raise ValueError(
                f"rule {rule_id!r} has no effective-dated variant; only "
                f"{FMT_003_RULE_ID} may appear in a run's rule versions")
        if version not in FMT_003_VERSIONS:
            raise ValueError(
                f"{FMT_003_RULE_ID} version {version!r} is not one of "
                f"{sorted(FMT_003_VERSIONS)}")


def _fmt_003_table(ctx: RecordContext) -> Mapping[int, Any]:
    """The prefix table for this record's run. Never raises: anything other
    than an explicit 1.1.0 from the run is the 1.0.0 table."""
    versions = ctx.dataset.get(RULE_VERSIONS_KEY)
    if isinstance(versions, Mapping) and versions.get(FMT_003_RULE_ID) == FMT_003_V1_1:
        return _ZIP3_TO_STATES_V1_1
    return _ZIP3_TO_STATES
