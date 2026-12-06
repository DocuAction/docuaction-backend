"""Employer and taxpayer identification numbers are masked before any text
reaches the model.

Covered: the dashed form NN-NNNNNNN wherever it appears, and a nine-digit
value (with or without the dash) that follows a label such as EIN, FEIN, TIN
or Tax ID. Not covered by these rules, and shown here not to be touched by
them: ZIP+4 codes, ten-digit provider numbers, telephone numbers, dates and
longer digit runs. All values are synthetic.
"""

from __future__ import annotations

import json

import pytest

from app.services import ai_engine
from app.services.pii_masking import get_pii_report, mask_pii

pytestmark = [pytest.mark.regression, pytest.mark.security]

TOKEN = "[TAX_ID_REDACTED]"
DIGITS = ("12-3456789", "123456789", "98-7654321", "987654321")


def _leaks(masked):
    return [d for d in DIGITS if d in masked]


@pytest.mark.parametrize("text", [
    "EIN 12-3456789",
    "EIN: 12-3456789",
    "EIN:12-3456789",
    "EIN=12-3456789",
    "EIN # 12-3456789",
    "EIN#12-3456789",
    "ein 12-3456789",
    "FEIN: 12-3456789.",
    "FEIN 123456789",
    "TIN=123456789",
    "TIN = 123456789",
    "TIN: 123456789",
    "TIN#123456789",
    "TIN 12-3456789",
    "(TIN 123456789)",
    'tin="123456789"',
    "EIN 123456789)",
    "EIN:123456789/2026",
    "Tax ID 12-3456789, ok",
    "Tax ID # 123456789x",
    "Tax ID: 123456789",
    "Tax-ID=123456789",
    "TaxID 123456789",
    "Tax ID No. 12-3456789",
    "Tax ID Number: 123456789",
    "Taxpayer ID 123456789",
    "Taxpayer Identification Number 12-3456789",
    "Tax Identification Number: 123456789",
    "Employer Identification Number 12-3456789",
    "Employer Identification No. 123456789",
    "Employer ID 12-3456789",
    "Federal Tax ID 98-7654321",
    "Federal EIN: 987654321",
    "EIN\t12-3456789",
    "EIN:\n12-3456789",
    "The vendor (EIN 12-3456789) and the payer (TIN 987654321) agreed.",
])
def test_a_labelled_tax_identifier_is_masked(text):
    masked, count = mask_pii(text, log_types=False)
    assert _leaks(masked) == [], masked
    assert TOKEN in masked
    assert count >= 1


@pytest.mark.parametrize("text", [
    "EIN: 12 3456789",
    "EIN 12 3456789.",
    "EIN 12\u20133456789",
    "EIN 12\u20143456789",
    "EIN 12\u20113456789",
    "EIN 12\u20103456789",
    "EIN 12\u22123456789",
    "TIN: 12\u20133456789;",
    "TIN (123456789)",
    "TIN [123456789]",
    "TIN (12-3456789)",
    'Employer Identification Number (EIN): 123456789"',
    "Employer Identification Number (EIN) 12-3456789",
    "Taxpayer Identification Number (TIN): 123456789",
    "Federal Employer Identification Number (FEIN) - 12-3456789",
    "E.I.N. 123456789)",
    "E.I.N.: 12-3456789",
    "F.E.I.N. 123456789",
    "T.I.N. 123456789",
    "E.I.N 123456789",
    '"tax_id": "123456789"',
    '"tax_id":"12-3456789"',
    '"taxId": "123456789"',
    '"tax-id": "123456789"',
    '"taxpayer_id": "123456789"',
    '"fein": "123456789"',
    '"ein": "123456789",',
    "'tin': '123456789'",
    '"vendorTaxId": "123456789"',
    '"vendor_tax_id": "123456789"',
    '"employer_id": "12-3456789"',
    "tax_id=123456789&next=1",
    "EIN|123456789|",
    "EIN | 12-3456789 |",
    "TIN,123456789,",
    "EIN \u2013 123456789",
    "EIN -- 123456789",
    "Tax ID No.: (12-3456789)",
    "Tax ID #: 123456789abc",
    "EIN 123456789abc",
    "EIN 123456789_x",
    "EIN:123456789-A",
])
def test_a_labelled_tax_identifier_is_masked_in_more_written_forms(text):
    masked, count = mask_pii(text, log_types=False)
    leaked = [d for d in ("123456789", "3456789") if d in masked]
    assert leaked == [], masked
    assert TOKEN in masked
    assert count >= 1


@pytest.mark.parametrize("text", [
    "Report DA-ARC-2026-019",
    "Report DA-ARC-2026-019 covers EIN handling",
    "See DA-ARC-2026-019 (TIN section)",
    "EIN: see page 12",
    "EIN (pending)",
    "TIN 12 345678",
    "EIN 12 34567890",
    "EIN 12  3456789",
    "Tax ID (617) 555-0123",
    "EIN 617-555-0123",
    "TIN 02101-1234",
    "Tax ID 2026-12-06",
    "the bulletin 12 pages",
    "tax_id: null",
    '"tax_id": ""',
    "EIN" + " " * 9 + "123456789",
])
def test_the_wider_label_rule_still_leaves_other_numbers_alone(text):
    masked, _count = mask_pii(text, log_types=False)
    assert TOKEN not in masked, masked


@pytest.mark.parametrize("text", [
    "Report DA-ARC-2026-019",
    "Report DA-ARC-2026-019 covers EIN handling",
    "See DA-ARC-2026-019 (TIN section)",
    "EIN: see page 12",
    "EIN (pending)",
    "TIN 12 345678",
    "TIN 02101-1234",
    "Tax ID 2026-12-06",
    "the bulletin 12 pages",
    "tax_id: null",
    '"tax_id": ""',
])
def test_text_the_wider_rule_does_not_apply_to_is_returned_unchanged(text):
    assert mask_pii(text, log_types=False) == (text, 0)


@pytest.mark.parametrize("text", [
    "12-3456789",
    "Remit to 12-3456789 by Friday",
    "id=12-3456789;",
    "(12-3456789)",
    "Vendor 98-7654321, Payer 12-3456789",
    "12-3456789\n98-7654321",
])
def test_the_dashed_form_is_masked_without_a_label(text):
    masked, count = mask_pii(text, log_types=False)
    assert _leaks(masked) == [], masked
    assert TOKEN in masked
    assert count >= 1


@pytest.mark.parametrize("text", [
    "ZIP 02101-1234",
    "Boston, MA 02101-1234",
    "NPI 1234567893",
    "Call (617) 555-0123",
    "Call 617-555-0123",
    "Dated 2026-12-06",
    "Period 12-2026",
    "Ref 12-34567890",
    "Ref 123-3456789",
    "Part AB12-3456789",
    "Lot 12-3456789-01",
    "Total 1234567890123",
    "Order (ref 123456789)",
    "The tin roof cost 1234 dollars",
    "EIN on file",
    "Tax ID pending",
    "TIN 12345678",
    "EIN 1234567890",
    "Ein Haus, 12345 Berlin",
])
def test_other_numbers_are_not_taken_for_tax_identifiers(text):
    masked, _count = mask_pii(text, log_types=False)
    assert TOKEN not in masked, masked


@pytest.mark.parametrize("text", [
    "ZIP 02101-1234",
    "Boston, MA 02101-1234",
    "Dated 2026-12-06",
    "Period 12-2026",
    "Ref 12-34567890",
    "Part AB12-3456789",
    "Order (ref 123456789)",
    "The tin roof cost 1234 dollars",
    "EIN on file",
    "Tax ID pending",
    "Ein Haus, 12345 Berlin",
])
def test_text_no_rule_applies_to_is_returned_unchanged(text):
    assert mask_pii(text, log_types=False) == (text, 0)


def test_the_mask_token_follows_the_existing_format_and_is_stable():
    masked, count = mask_pii("EIN 12-3456789 and SSN 123-45-6789", log_types=False)
    assert masked == f"{TOKEN} and SSN [SSN_REDACTED]"
    assert count == 2
    assert mask_pii(masked, log_types=False) == (masked, 0)


def test_the_report_names_the_type_and_not_the_value():
    report = get_pii_report("EIN 12-3456789")
    assert report["types"].get("TAX_ID", 0) >= 1
    assert "12-3456789" not in json.dumps(report)


def test_the_tax_identifier_rules_stay_fast_on_long_repetitive_text():
    """Times the two tax-identifier rules only, on inputs built to make a
    pattern retry: many labels, long runs of separators, many dashes."""
    import re
    import time

    from app.services.pii_masking import PATTERNS

    rules = [pattern for pattern, _token, kind in PATTERNS if kind == "TAX_ID"]
    assert len(rules) == 2
    cap = 50_000
    units = ["E.I.N. ", "E.", "F.E.I.N", "T.I.N.", "EIN(", "EIN (", "((((", "EIN \u2013 ", "\u2013",
             "Employer Identification Number (EIN): ", "Tax ID No. (TIN) ", "(EIN)", "(TIN) (",
             'tax_id": "', "tax_id", "taxpayer_", "Tax_-_", "EIN|", "|", "12 ", "12\u2013", "12 3456789",
             "EIN 12 345678 ", "EIN:=#|\"'()[],-", "Number ", "No. ", "# ", "EIN 1", "TIN 12-", "ein"]
    hostile = [(unit * (cap // len(unit) + 1))[:cap] + tail
               for unit in units for tail in ("", "1", "123456789", " 12 3456789", "x")]
    hostile += [
        "Tax " * 50_000,
        ("EIN" + " " * 50) * 5_000,
        "12-" * 50_000,
        "Employer-" * 30_000,
        "EIN:=#" * 30_000 + "1",
        "12-345678" * 20_000,
    ]
    for text in hostile:
        for rule in rules:
            started = time.perf_counter()
            re.sub(rule, "[TAX_ID_REDACTED]", text, flags=re.IGNORECASE)
            assert time.perf_counter() - started < 1.0, (rule, text[:20])


async def test_no_tax_identifier_reaches_the_model_prompt(monkeypatch):
    """Through the engine's real entry point; only the model call is replaced."""
    prompts = []

    async def _model(model_type, system_prompt, user_prompt):
        prompts.append(user_prompt)
        return json.dumps({"summary": "synthetic", "confidence": 0.9, "tasks": [],
                           "decisions": [], "follow_ups": []})

    async def _log(**_kwargs):
        pass

    monkeypatch.setattr(ai_engine, "_call_model", _model)
    monkeypatch.setattr(ai_engine, "log_ai_request", _log)
    filler = "This synthetic agreement sets out ordinary commercial terms between two parties. " * 6
    text = (filler + "The vendor, EIN 12-3456789, invoices monthly. Payer TIN=123456789) is on file. "
            "Federal Tax ID # 98-7654321 applies; see also Tax ID 987654321x. " + filler)

    result = await ai_engine.process_document(document_text=text, action_type="summary",
                                              user_id="synthetic-user", document_id="synthetic-doc")

    assert len(prompts) == 1
    assert _leaks(prompts[0]) == [], "a tax identifier was sent to the model"
    assert prompts[0].count(TOKEN) == 4
    assert result["_meta"]["pii_items_masked"] >= 4
