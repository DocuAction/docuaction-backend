"""
PII Masking Service
Detects and redacts sensitive data BEFORE any content reaches the AI model.
The AI generates outputs from the redacted version only.
"""

import re
import logging
from typing import List, Tuple

logger = logging.getLogger("docuaction.pii")

# ═══ PII PATTERNS ═══

PATTERNS = [
    # Employer / taxpayer identification number (EIN, FEIN, TIN, Tax ID).
    # These two come first so a labelled nine-digit value is classified as a
    # tax identifier before the nine-digit SSN rule below sees it.
    #  1. A label, then the number. The label is replaced with the value.
    #     Label:   EIN / FEIN / TIN, also written with dots (E.I.N.), not
    #              directly after a letter or digit; or Tax / Taxpayer /
    #              Employer + ID / Identification, joined by nothing, spaces,
    #              "_" or "-" (tax_id, taxId, tax-id, taxpayer_id), anywhere,
    #              so vendorTaxId and vendor_tax_id are covered.
    #     Then, each optional: Number / No. / Num / #; a bracketed
    #              abbreviation such as (EIN).
    #     Between: up to eight of white space : = # | " ' ( ) [ ] , . _ and
    #              the hyphen and dash characters.
    #     Number:  nine digits, or two digits + one hyphen, dash or space +
    #              seven digits; not followed by another digit (so a longer
    #              number is not cut into one). Anything else may follow.
    #  2. The dashed form NN-NNNNNNN on its own, when it is not part of a
    #     longer run of letters, digits or hyphenated digits.
    # Dash characters: U+2010 to U+2015 (includes the non-breaking hyphen, en
    # dash and em dash) and U+2212 (minus). Every repetition is bounded and
    # none is nested, so neither pattern can backtrack at length.
    (r'(?:(?<![A-Za-z0-9])(?:(?:F\.?)?E\.?I\.?N|T\.?I\.?N)\.?'
     r'|(?:Tax(?:payer)?|Employer)[\s_-]{0,3}(?:ID|Identification))'
     r'(?:[\s_-]{0,3}(?:Number|Num\.?|No\.?|\#))?'
     r'(?:\s{0,2}\((?:F?EIN|TIN)\))?'
     r"""[\s:=#|"'()\[\],._\-‐-―−]{0,8}"""
     r'\d{2}[\-‐-―− ]?\d{7}(?!\d)', '[TAX_ID_REDACTED]', 'TAX_ID'),
    (r'(?<![\w-])\d{2}-\d{7}(?!-?\d)', '[TAX_ID_REDACTED]', 'TAX_ID'),

    # SSN: 123-45-6789 or 123456789
    (r'\b\d{3}-\d{2}-\d{4}\b', '[SSN_REDACTED]', 'SSN'),
    (r'\b\d{9}\b(?=\s|$|[.,;])', '[SSN_REDACTED]', 'SSN'),

    # Credit card: 16 digits with optional separators
    (r'\b\d{4}[-\s]?\d{4}[-\s]?\d{4}[-\s]?\d{4}\b', '[CC_REDACTED]', 'CREDIT_CARD'),

    # Phone: various US formats
    (r'\b(?:\+1[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b', '[PHONE_REDACTED]', 'PHONE'),

    # Email addresses. This pattern defines the rule; it is applied by
    # _email_spans below (same matches, linear time), not by the engine.
    (r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b', '[EMAIL_REDACTED]', 'EMAIL'),

    # Date of birth patterns (DOB: MM/DD/YYYY)
    (r'\b(?:DOB|Date of Birth|Born)[:\s]*\d{1,2}[/\-]\d{1,2}[/\-]\d{2,4}\b', '[DOB_REDACTED]', 'DOB'),

    # Medical Record Number (MRN)
    (r'\b(?:MRN|Medical Record)[:\s#]*\d{6,10}\b', '[MRN_REDACTED]', 'MRN'),

    # Driver's License
    (r'\b(?:DL|Driver.?s?\s*License)[:\s#]*[A-Z0-9]{6,12}\b', '[DL_REDACTED]', 'DRIVERS_LICENSE'),

    # Bank account numbers (8-17 digits preceded by account keywords)
    (r'\b(?:account|acct)[:\s#]*\d{8,17}\b', '[ACCOUNT_REDACTED]', 'BANK_ACCOUNT'),

    # Routing numbers
    (r'\b(?:routing|ABA)[:\s#]*\d{9}\b', '[ROUTING_REDACTED]', 'ROUTING'),

    # IP addresses
    (r'\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b', '[IP_REDACTED]', 'IP_ADDRESS'),

    # Passport numbers
    (r'\b(?:passport)[:\s#]*[A-Z0-9]{6,9}\b', '[PASSPORT_REDACTED]', 'PASSPORT'),
]


# ═══ E-MAIL: SAME MATCHES AS THE PATTERN ABOVE, IN LINEAR TIME ═══
#
# The EMAIL pattern in PATTERNS is the definition of what is masked, but it is
# not run on document text: on a long run of name characters with no "@" (or
# with an "@" that is not followed by a valid domain) the regular-expression
# engine starts again at every word boundary and rescans the run, so the time
# grows with the square of the length. _email_spans finds exactly the matches
# that pattern would find, by working outwards from each "@":
#
#   - the name part is the unbroken run of name characters ending at the "@";
#     the match starts at the first position in that run where the pattern's
#     leading word boundary holds (and not before the end of the previous match);
#   - the domain part is matched from the "@" with the pattern's own domain
#     expression. Runs before and after different "@" signs do not overlap, so
#     the text is scanned a fixed number of times.
#
# The character classes are the pattern's own, compiled with the same flag, so
# every character is classified exactly as before.

_EMAIL_NAME_RUN = re.compile(r'[A-Za-z0-9._%+-]+', re.IGNORECASE)
_EMAIL_NAME_START = re.compile(r'\b[A-Za-z0-9._%+-]', re.IGNORECASE)
_EMAIL_DOMAIN = re.compile(r'@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b', re.IGNORECASE)


def _email_spans(text: str) -> List[Tuple[int, int]]:
    """(start, end) of every e-mail address the EMAIL pattern matches in
    `text`, in order and without overlaps."""
    spans: List[Tuple[int, int]] = []
    previous_end = 0
    length = len(text)
    for run in _EMAIL_NAME_RUN.finditer(text):
        at = run.end()
        if at >= length or text[at] != "@":
            continue
        first = max(run.start(), previous_end)
        if first >= at:
            continue
        start = _EMAIL_NAME_START.search(text, first, at)
        if start is None:
            continue
        domain = _EMAIL_DOMAIN.match(text, at)
        if domain is None:
            continue
        spans.append((start.start(), domain.end()))
        previous_end = domain.end()
    return spans


def _spans(pattern: str, pii_type: str, text: str) -> List[Tuple[int, int]]:
    """Where one rule matches. Every rule is its pattern, except EMAIL."""
    if pii_type == 'EMAIL':
        return _email_spans(text)
    return [m.span() for m in re.finditer(pattern, text, re.IGNORECASE)]


def _replace_spans(text: str, spans: List[Tuple[int, int]], replacement: str) -> str:
    parts = []
    position = 0
    for start, end in spans:
        parts.append(text[position:start])
        parts.append(replacement)
        position = end
    parts.append(text[position:])
    return "".join(parts)


def _with_overlapping_matches(text: str, addresses: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    """Widen each address to cover any other rule's match that overlaps it, so
    replacing the address cannot leave the rest of that match behind."""
    if not addresses:
        return addresses
    spans = [(start, end, True) for start, end in addresses]
    spans += [(start, end, False) for pattern, _, pii_type in PATTERNS if pii_type != 'EMAIL'
              for start, end in _spans(pattern, pii_type, text)]
    groups: list = []                      # [start, end, holds an address], one pass
    for start, end, is_address in sorted(spans):
        if groups and start < groups[-1][1]:
            groups[-1][1] = max(groups[-1][1], end)
            groups[-1][2] = groups[-1][2] or is_address
        else:
            groups.append([start, end, is_address])
    return [(start, end) for start, end, holds_address in groups if holds_address]


def mask_pii(text: str, log_types: bool = True) -> Tuple[str, int]:
    """
    Scan text for PII patterns and replace with classification tokens.
    
    Returns:
        Tuple of (masked_text, count_of_items_redacted)
    """
    if not text:
        return text, 0

    masked = text
    total_count = 0
    type_counts = {}

    # E-mail first: a number rule applied to the part before the "@" would break
    # the address and leave its domain unmasked.
    for pattern, replacement, pii_type in sorted(PATTERNS, key=lambda rule: rule[2] != 'EMAIL'):
        if pii_type == 'EMAIL':
            spans = _with_overlapping_matches(masked, _email_spans(masked))
            count = len(spans)
            if count > 0:
                masked = _replace_spans(masked, spans, replacement)
        else:
            matches = re.findall(pattern, masked, re.IGNORECASE)
            count = len(matches)
            if count > 0:
                masked = re.sub(pattern, replacement, masked, flags=re.IGNORECASE)
        if count > 0:
            total_count += count
            type_counts[pii_type] = type_counts.get(pii_type, 0) + count

    if total_count > 0 and log_types:
        logger.info(f"PII masked: {total_count} items — {type_counts}")

    return masked, total_count


def get_pii_report(text: str) -> dict:
    """
    Scan text and return a report of PII found without modifying it.
    Used for compliance dashboards.
    """
    report = {"total": 0, "types": {}, "locations": []}

    for pattern, _, pii_type in PATTERNS:
        for start, end in _spans(pattern, pii_type, text):
            report["total"] += 1
            report["types"][pii_type] = report["types"].get(pii_type, 0) + 1
            report["locations"].append({
                "type": pii_type,
                "start": start,
                "end": end,
                "length": end - start,
            })

    return report
