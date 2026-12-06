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

Bandit findings are suppressed inline, one line and one rule at a time:

    ...  # nosec B608  # BEX-B608-01: <short reason>

Every such marker must cite a `bandit` entry in the same register, and
`validate` cross-checks the two: the entry names the rule, the file and how many
markers the file carries, plus rationale, compensating controls, owner,
recorded_on and expires (<= 90 days). A bare `# nosec`, a marker without a
register id, a marker count that drifted, an entry no marker uses, or an expired
entry all fail the step, so an inline suppression cannot outlive its review.

Usage:
  python scripts/ci/scanner_exceptions.py validate [--file F] [--today YYYY-MM-DD]
                                                   [--source-root app]
  python scripts/ci/scanner_exceptions.py pip-audit-args [--file F] [--today ...]
      prints one `--ignore-vuln ID` pair per valid entry (nothing if none)
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import io
import json
import re
import sys
import tokenize
from pathlib import Path
from typing import Any, Dict, List, Tuple

DEFAULT_FILE = Path(".github/security-exceptions.json")
MAX_DAYS = 90
MIN_JUSTIFICATION = 30
REQUIRED = ("id", "package", "justification", "owner", "approved_on", "expires")
_ID = re.compile(r"^(GHSA(-[23456789cfghjmpqrvwx]{4}){3}|PYSEC-\d{4}-\d+|CVE-\d{4}-\d{4,})$")

DEFAULT_SOURCE_ROOT = Path("app")           # what `bandit -r app/` scans
BANDIT_REQUIRED = ("id", "rule", "path", "occurrences", "justification",
                   "compensating_controls", "owner", "recorded_on", "expires")
_BANDIT_ID = re.compile(r"^BEX-(B\d{3})-\d{2,}$")
_NOSEC = re.compile(r"#\s*nosec\b", re.I)
#: The only accepted spelling: one rule, then the register id and a reason.
_NOSEC_MARKER = re.compile(r"#\s*nosec (B\d{3})\s+# (BEX-B\d{3}-\d{2,}): \S.{9,}$")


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


def load_bandit(path: Path, today: dt.date) -> List[Dict[str, Any]]:
    """Return the valid `bandit` entries, or raise ExceptionFileError listing every problem.

    The key is optional (absent means no inline suppression is sanctioned).
    """
    if not path.exists():
        return []
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ExceptionFileError(f"{path}: not valid JSON ({exc})") from exc
    entries = doc.get("bandit", []) if isinstance(doc, dict) else None
    if not isinstance(entries, list):
        raise ExceptionFileError(f"{path}: top-level key 'bandit' must be a list")

    errors: List[str] = []
    seen = set()
    for n, e in enumerate(entries):
        where = f"{path} bandit[{n}]"
        if not isinstance(e, dict):
            errors.append(f"{where}: must be an object")
            continue
        missing = [k for k in BANDIT_REQUIRED if not str(e.get(k) or "").strip()]
        if missing:
            errors.append(f"{where}: missing {', '.join(missing)}")
            continue
        m = _BANDIT_ID.match(str(e["id"]))
        if not m:
            errors.append(f"{where}: id '{e['id']}' is not of the form BEX-B608-01")
        elif m.group(1) != e["rule"]:
            errors.append(f"{where}: id '{e['id']}' does not match rule '{e['rule']}'")
        if e["id"] in seen:
            errors.append(f"{where}: duplicate id '{e['id']}'")
        seen.add(e["id"])
        if not isinstance(e["occurrences"], int) or isinstance(e["occurrences"], bool) or e["occurrences"] < 1:
            errors.append(f"{where}: occurrences must be a positive integer")
        if "\\" in str(e["path"]) or str(e["path"]).startswith(("/", ".")):
            errors.append(f"{where}: path must be repo-relative with forward slashes")
        for field in ("justification", "compensating_controls"):
            if len(str(e[field]).strip()) < MIN_JUSTIFICATION:
                errors.append(f"{where}: {field} shorter than {MIN_JUSTIFICATION} characters")
        recorded = _date(e["recorded_on"], "recorded_on", where, errors)
        expires = _date(e["expires"], "expires", where, errors)
        if recorded and expires:
            if expires <= recorded:
                errors.append(f"{where}: expires must be after recorded_on")
            elif (expires - recorded).days > MAX_DAYS:
                errors.append(f"{where}: lifetime {(expires - recorded).days} days exceeds {MAX_DAYS}")
            if recorded > today:
                errors.append(f"{where}: recorded_on is in the future")
            if expires < today:
                errors.append(f"{where}: EXPIRED on {expires.isoformat()} - renew with a new "
                              f"review or fix the code")
    if errors:
        raise ExceptionFileError("\n".join(errors))
    return entries


def find_nosec_markers(root: Path) -> Tuple[List[Tuple[str, int, str, str]], List[str]]:
    """Every `# nosec` COMMENT under `root`: ([(path, line, rule, id)], [problems]).

    Comments only (tokenised), so SQL or prose that merely contains the word is
    not a marker. A marker that is not exactly `# nosec BXXX  # BEX-BXXX-NN: reason`
    is a problem: a bare `# nosec` would silence every rule on its line.
    """
    found: List[Tuple[str, int, str, str]] = []
    problems: List[str] = []
    for py in sorted(root.rglob("*.py")):
        rel = f"{root.name}/{py.relative_to(root).as_posix()}"      # as the register spells it
        try:
            source = py.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            # A file that cannot be read cannot be shown to be free of markers.
            problems.append(f"{rel}: unreadable ({type(exc).__name__}); cannot check for nosec markers")
            continue
        if not _NOSEC.search(source):
            continue
        try:
            comments = [(t.start[0], t.string) for t in tokenize.generate_tokens(io.StringIO(source).readline)
                        if t.type == tokenize.COMMENT]
        except (tokenize.TokenError, SyntaxError) as exc:
            problems.append(f"{rel}: cannot tokenise ({type(exc).__name__}); cannot check its nosec markers")
            continue
        for line, comment in comments:
            if not _NOSEC.search(comment):
                continue
            m = _NOSEC_MARKER.search(comment)
            if not m:
                problems.append(f"{rel}:{line}: nosec marker must read "
                                f"'# nosec BXXX  # BEX-BXXX-NN: reason' (one rule, a register id, a reason)")
                continue
            found.append((rel, line, m.group(1), m.group(2)))
    return found, problems


def check_bandit_markers(entries: List[Dict[str, Any]], root: Path) -> None:
    """Raise ExceptionFileError unless inline markers and register entries agree exactly."""
    if not root.is_dir():
        if entries:
            raise ExceptionFileError(f"source root '{root}' not found, but the register has bandit entries")
        return
    found, errors = find_nosec_markers(root)
    by_id = {e["id"]: e for e in entries}
    used: Dict[str, int] = collections.Counter()
    for rel, line, rule, ex_id in found:
        e = by_id.get(ex_id)
        if e is None:
            errors.append(f"{rel}:{line}: nosec cites {ex_id}, which is not in the register")
            continue
        if rule != e["rule"]:
            errors.append(f"{rel}:{line}: nosec {rule} cites {ex_id}, which covers {e['rule']}")
        if rel != str(e["path"]):
            errors.append(f"{rel}:{line}: nosec cites {ex_id}, which covers {e['path']}")
        used[ex_id] += 1
    for e in entries:
        n = used.get(e["id"], 0)
        if n != e["occurrences"]:
            errors.append(f"bandit entry {e['id']}: register records {e['occurrences']} marker(s) in "
                          f"{e['path']}, the code has {n} - re-review and update both together")
    if errors:
        raise ExceptionFileError("\n".join(errors))


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=["validate", "pip-audit-args"])
    ap.add_argument("--file", type=Path, default=DEFAULT_FILE)
    ap.add_argument("--today", type=dt.date.fromisoformat, default=None)
    ap.add_argument("--source-root", type=Path, default=DEFAULT_SOURCE_ROOT,
                    help="tree whose `# nosec` markers must match the register's bandit entries")
    args = ap.parse_args(argv)
    today = args.today or dt.datetime.now(dt.timezone.utc).date()
    try:
        entries = load(args.file, today)
    except ExceptionFileError as exc:
        print(f"::error::invalid scanner exceptions file\n{exc}", file=sys.stderr)
        return 2
    if args.command == "validate":
        try:
            bandit = load_bandit(args.file, today)
            check_bandit_markers(bandit, args.source_root)
        except ExceptionFileError as exc:
            print(f"::error::invalid Bandit exceptions (register vs inline nosec markers)\n{exc}",
                  file=sys.stderr)
            return 2
        print(f"scanner exceptions: {len(bandit)} valid Bandit entr"
              f"{'y' if len(bandit) == 1 else 'ies'} covering "
              f"{sum(e['occurrences'] for e in bandit)} inline marker(s) under {args.source_root}")
        for e in bandit:
            print(f"  {e['id']} {e['path']} x{e['occurrences']} owner={e['owner']} expires={e['expires']}")
            if str(e.get("approval_status") or "").strip().lower() != "approved":
                # Visible, not fatal: whether an unapproved entry should fail the job is an owner decision.
                print(f"::warning::Bandit exception {e['id']} is PENDING OWNER APPROVAL "
                      f"(approval_status={e.get('approval_status') or 'not recorded'})")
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
