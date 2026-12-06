"""Reviewed, time-boxed scanner exceptions for the PR Security Scan (2026-12-05).

The Security Scan used to end every scanner with `|| true`, so a critical
advisory and a clean run looked the same. The scanners now fail the job. The
ONLY sanctioned way to let one known advisory through is an entry in
`.github/security-exceptions.json`; this script validates that file and turns
the valid entries into scanner arguments. It never invents an exception.

Every entry must carry:
  id             advisory id exactly as pip-audit reports it (GHSA-/PYSEC-/CVE-)
  package        the affected distribution name
  justification  why accepting it is safe for now (>= 30 characters)
  owner          the accountable person (a GitHub login or a name)
  approved_on    ISO date the owner approved it
  expires        ISO date, after approved_on and at most 90 days after it

An entry that is malformed, expired, or lives longer than 90 days is an ERROR:
the step fails and says why. An expired exception never silently lapses into
"ignored"; it lapses into a red job.

Usage:
  python scripts/ci/scanner_exceptions.py validate [--file F] [--today YYYY-MM-DD]
  python scripts/ci/scanner_exceptions.py pip-audit-args [--file F] [--today ...]
      prints one `--ignore-vuln ID` pair per valid entry (nothing if none)
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List

DEFAULT_FILE = Path(".github/security-exceptions.json")
MAX_DAYS = 90
MIN_JUSTIFICATION = 30
REQUIRED = ("id", "package", "justification", "owner", "approved_on", "expires")
_ID = re.compile(r"^(GHSA(-[23456789cfghjmpqrvwx]{4}){3}|PYSEC-\d{4}-\d+|CVE-\d{4}-\d{4,})$")


class ExceptionFileError(ValueError):
    """The exceptions file is invalid; the message lists every problem."""


def _date(value: Any, field: str, where: str, errors: List[str]):
    try:
        return dt.date.fromisoformat(str(value))
    except ValueError:
        errors.append(f"{where}: '{field}' is not an ISO date (YYYY-MM-DD)")
        return None


def load(path: Path, today: dt.date) -> List[Dict[str, Any]]:
    """Return the valid entries, or raise ExceptionFileError listing every problem."""
    if not path.exists():
        return []
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ExceptionFileError(f"{path}: not valid JSON ({exc})") from exc
    entries = doc.get("pip_audit") if isinstance(doc, dict) else None
    if not isinstance(entries, list):
        raise ExceptionFileError(f"{path}: top-level key 'pip_audit' must be a list")

    errors: List[str] = []
    seen = set()
    for n, e in enumerate(entries):
        where = f"{path} pip_audit[{n}]"
        if not isinstance(e, dict):
            errors.append(f"{where}: must be an object")
            continue
        missing = [k for k in REQUIRED if not str(e.get(k) or "").strip()]
        if missing:
            errors.append(f"{where}: missing {', '.join(missing)}")
            continue
        if not _ID.match(str(e["id"])):
            errors.append(f"{where}: id '{e['id']}' is not a GHSA/PYSEC/CVE id")
        if e["id"] in seen:
            errors.append(f"{where}: duplicate id '{e['id']}'")
        seen.add(e["id"])
        if len(str(e["justification"]).strip()) < MIN_JUSTIFICATION:
            errors.append(f"{where}: justification shorter than {MIN_JUSTIFICATION} characters")
        approved = _date(e["approved_on"], "approved_on", where, errors)
        expires = _date(e["expires"], "expires", where, errors)
        if approved and expires:
            if expires <= approved:
                errors.append(f"{where}: expires must be after approved_on")
            elif (expires - approved).days > MAX_DAYS:
                errors.append(f"{where}: lifetime {(expires - approved).days} days exceeds {MAX_DAYS}")
            if approved > today:
                errors.append(f"{where}: approved_on is in the future")
            if expires < today:
                errors.append(f"{where}: EXPIRED on {expires.isoformat()} - renew with a new "
                              f"review or fix the dependency")
    if errors:
        raise ExceptionFileError("\n".join(errors))
    return entries


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=["validate", "pip-audit-args"])
    ap.add_argument("--file", type=Path, default=DEFAULT_FILE)
    ap.add_argument("--today", type=dt.date.fromisoformat, default=None)
    args = ap.parse_args(argv)
    today = args.today or dt.datetime.now(dt.timezone.utc).date()
    try:
        entries = load(args.file, today)
    except ExceptionFileError as exc:
        print(f"::error::invalid scanner exceptions file\n{exc}", file=sys.stderr)
        return 2
    if args.command == "validate":
        print(f"scanner exceptions: {len(entries)} valid pip-audit entr"
              f"{'y' if len(entries) == 1 else 'ies'} in {args.file}")
        for e in entries:
            print(f"  {e['id']} ({e['package']}) owner={e['owner']} expires={e['expires']}")
        return 0
    for e in entries:
        print(f"--ignore-vuln {e['id']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
