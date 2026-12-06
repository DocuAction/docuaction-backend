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

Two further rules make the register fail closed (2026-12-06):

  APPROVAL     An entry counts only when `approval_status` is exactly
               "approved" AND `approved_by` names a person AND `approved_on` is
               an ISO date on or after `recorded_on` and not in the future.
               Anything else ("pending owner review", blank, a typo) FAILS
               `validate` (exit 3). Recording an exception is not approving it,
               and this script never writes an approval.

  FINGERPRINT  Each entry lists its marker sites: {"symbol", "fingerprint"}.
               The fingerprint is the SHA-256 of the marked statement's source
               (comments, blank lines and trailing whitespace removed; string
               contents untouched) together with every definition in the same
               file that the statement refers to, followed transitively. A
               change to the statement, or to a fragment it interpolates, makes
               the fingerprint differ and FAILS `validate` (exit 2) until the
               statement is re-reviewed and the register updated. Names imported
               from other modules are outside the fingerprint. A marker is
               accepted only on a module-level assignment.

  LIMITS       This script cannot tell who edited the register. A change that
               alters a statement, its fingerprint and nothing else while the
               entry still says "approved" passes; the control for that is
               review of every change to the register and to this script.
               pip_audit entries are not yet under the approval rule (the list
               is empty), and a missing register file means "no exceptions".

Usage:
  python scripts/ci/scanner_exceptions.py validate [--file F] [--today YYYY-MM-DD]
                                                   [--source-root app]
      exit 0 valid and approved; 2 invalid, drifted or expired; 3 valid but
      not approved
  python scripts/ci/scanner_exceptions.py fingerprints [--source-root app]
      prints the current symbol and fingerprint of every marker site, for a
      reviewer to copy into the register AFTER re-reading the statement
  python scripts/ci/scanner_exceptions.py pip-audit-args [--file F] [--today ...]
      prints one `--ignore-vuln ID` pair per valid entry (nothing if none)
"""

from __future__ import annotations

import argparse
import ast
import collections
import datetime as dt
import hashlib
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
                   "compensating_controls", "owner", "recorded_on", "expires", "sites")
#: The one value of `approval_status` that counts. Compared exactly.
APPROVED = "approved"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_UNASSIGNED = re.compile(r"to be assigned|tbd|unassigned|pending", re.I)
EXIT_INVALID, EXIT_NOT_APPROVED = 2, 3
_BANDIT_ID = re.compile(r"^BEX-(B\d{3})-\d{2,}$")
#: At least as wide as Bandit's own pattern (`#\s*nosec:?\s*...`, no word
#: boundary, any case): Bandit treats `# nosecx` or `#nosec_ok` as a blanket
#: suppression, so the validator must see them too and reject them.
_NOSEC = re.compile(r"#\s*nosec", re.I)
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
        sites = e["sites"]
        if (not isinstance(sites, list) or not all(
                isinstance(s, dict) and str(s.get("symbol") or "").strip()
                and _SHA256.match(str(s.get("fingerprint") or "")) for s in sites)):
            errors.append(f"{where}: sites must be a list of {{symbol, fingerprint}} with a "
                          f"64-character lowercase SHA-256 fingerprint")
        elif len(sites) != e["occurrences"]:
            errors.append(f"{where}: {len(sites)} site(s) listed for {e['occurrences']} occurrence(s)")
        elif len({s["symbol"] for s in sites}) != len(sites):
            errors.append(f"{where}: duplicate site symbol")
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


def _normalised(source: str, first: int, last: int) -> str:
    """Lines first..last of `source` without comments, blank lines or trailing
    whitespace. Text inside a string is otherwise kept as written (leading and
    interior whitespace counts); a blank line or trailing spaces inside a
    multi-line string are dropped like any other."""
    comments = collections.defaultdict(list)
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.COMMENT:
            comments[tok.start[0]].append(tok.start[1])
    out = []
    for number, line in enumerate(source.splitlines(), start=1):
        if first <= number <= last:
            if comments.get(number):
                line = line[:min(comments[number])]
            if line.strip():
                out.append(line.rstrip())
    return "\n".join(out)


def _module_definitions(tree: ast.Module) -> Dict[str, ast.stmt]:
    """Module-level name -> the statement that defines it (last one wins)."""
    out: Dict[str, ast.stmt] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out[node.name] = node
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    out[target.id] = node
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            out[node.target.id] = node
    return out


def _span(node: ast.stmt) -> Tuple[int, int]:
    first = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])])
    return first, node.end_lineno or node.lineno


def site_fingerprint(source: str, line: int) -> Tuple[str, str]:
    """(symbol, fingerprint) for the statement a marker on `line` belongs to.

    The statement is the innermost one whose lines include `line`. Its symbol is
    the name it assigns when it is a module-level assignment, else
    `<enclosing function>:<statement kind>`. The fingerprint covers the
    statement and, transitively, every module-level definition in the same file
    that it loads by name.
    """
    tree = ast.parse(source)
    best, owner = None, None
    for node in ast.walk(tree):
        if isinstance(node, ast.stmt) and node.lineno <= line <= (node.end_lineno or node.lineno):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if owner is None or node.lineno >= owner.lineno:
                    owner = node
            if best is None or (node.end_lineno - node.lineno, -node.lineno) < (best.end_lineno - best.lineno, -best.lineno):
                best = node
    if best is None:
        raise ValueError(f"no statement on line {line}")
    definitions = _module_definitions(tree)
    targets = [t.id for t in getattr(best, "targets", []) if isinstance(t, ast.Name)]
    if isinstance(best, ast.AnnAssign) and isinstance(best.target, ast.Name):
        targets = [best.target.id]
    if targets and definitions.get(targets[0]) is best:
        symbol = targets[0]
    else:
        # Only a module-level assignment can be an excepted site. Inside a
        # function a fragment built on an earlier line would be outside the
        # fingerprint, so such a marker is refused rather than half-covered.
        raise ValueError("marker is not on a module-level assignment")

    parts = [("", _normalised(source, *_span(best)))]
    seen, queue = set(), [best]
    while queue:
        node = queue.pop()
        for name in sorted({n.id for n in ast.walk(node)
                            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}):
            definition = definitions.get(name)
            if definition is None or definition is best or name in seen:
                continue
            seen.add(name)
            parts.append((name, _normalised(source, *_span(definition))))
            queue.append(definition)
    digest = hashlib.sha256()
    for name, text_ in [parts[0]] + sorted(parts[1:]):
        digest.update(f"\x00{name}\x00{text_}".encode("utf-8"))
    return symbol, digest.hexdigest()


def current_sites(root: Path) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Every marker site under `root` with its symbol and fingerprint."""
    found, problems = find_nosec_markers(root)
    sources: Dict[str, str] = {}
    out = []
    for rel, line, rule, ex_id in found:
        if rel not in sources:
            sources[rel] = (root.parent / rel if (root.parent / rel).exists()
                            else root / Path(rel).relative_to(root.name)).read_text(encoding="utf-8")
        try:
            symbol, fingerprint = site_fingerprint(sources[rel], line)
        except (SyntaxError, ValueError) as exc:
            problems.append(f"{rel}:{line}: cannot fingerprint the marked statement ({exc}); only a "
                            f"module-level assignment can carry a governed nosec marker")
            continue
        out.append({"path": rel, "line": line, "rule": rule, "id": ex_id,
                    "symbol": symbol, "fingerprint": fingerprint})
    return out, problems


def check_bandit_markers(entries: List[Dict[str, Any]], root: Path) -> None:
    """Raise ExceptionFileError unless inline markers and register entries agree exactly,
    including the fingerprint of every marked statement."""
    if not root.is_dir():
        if entries:
            raise ExceptionFileError(f"source root '{root}' not found, but the register has bandit entries")
        return
    found, errors = current_sites(root)
    by_id = {e["id"]: e for e in entries}
    used: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)
    for site in found:
        rel, line, rule, ex_id = site["path"], site["line"], site["rule"], site["id"]
        e = by_id.get(ex_id)
        if e is None:
            errors.append(f"{rel}:{line}: nosec cites {ex_id}, which is not in the register")
            continue
        if rule != e["rule"]:
            errors.append(f"{rel}:{line}: nosec {rule} cites {ex_id}, which covers {e['rule']}")
        if rel != str(e["path"]):
            errors.append(f"{rel}:{line}: nosec cites {ex_id}, which covers {e['path']}")
        used[ex_id].append(site)
    for e in entries:
        sites = used.get(e["id"], [])
        if len(sites) != e["occurrences"]:
            errors.append(f"bandit entry {e['id']}: register records {e['occurrences']} marker(s) in "
                          f"{e['path']}, the code has {len(sites)} - re-review and update both together")
            continue
        recorded = {s["symbol"]: s["fingerprint"] for s in e["sites"]}
        for site in sites:
            want = recorded.pop(site["symbol"], None)
            if want is None:
                errors.append(f"{site['path']}:{site['line']}: {e['id']} marks '{site['symbol']}', "
                              f"which the register does not list as a reviewed site")
            elif want != site["fingerprint"]:
                errors.append(f"{site['path']}:{site['line']}: {e['id']} '{site['symbol']}' CHANGED since it "
                              f"was reviewed (fingerprint {site['fingerprint'][:12]}..., register "
                              f"{want[:12]}...) - re-read the statement and what it interpolates, then "
                              f"record the new fingerprint and a new approval")
        for symbol in sorted(recorded):
            errors.append(f"bandit entry {e['id']}: reviewed site '{symbol}' has no marker in {e['path']}")
    if errors:
        raise ExceptionFileError("\n".join(errors))


def unapproved(entries: List[Dict[str, Any]], today: dt.date) -> List[str]:
    """One line per entry that is not explicitly, completely approved."""
    out = []
    for e in entries:
        status = e.get("approval_status")
        who = str(e.get("approved_by") or "").strip()
        if status != APPROVED:
            out.append(f"bandit entry {e['id']}: NOT APPROVED (approval_status="
                       f"{status if isinstance(status, str) and status else 'not recorded'!r}; "
                       f"only the exact value '{APPROVED}' counts)")
            continue
        if not who or _UNASSIGNED.search(who):
            out.append(f"bandit entry {e['id']}: NOT APPROVED (approved_by does not name a person)")
            continue
        try:
            when = dt.date.fromisoformat(str(e.get("approved_on")))
        except ValueError:
            out.append(f"bandit entry {e['id']}: NOT APPROVED (approved_on is not an ISO date)")
            continue
        if when > today:
            out.append(f"bandit entry {e['id']}: NOT APPROVED (approved_on is in the future)")
        elif when < dt.date.fromisoformat(str(e["recorded_on"])):
            out.append(f"bandit entry {e['id']}: NOT APPROVED (approved_on is before recorded_on: the "
                       f"approval predates what it approves)")
    return out


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=["validate", "pip-audit-args", "fingerprints"])
    ap.add_argument("--file", type=Path, default=DEFAULT_FILE)
    ap.add_argument("--today", type=dt.date.fromisoformat, default=None)
    ap.add_argument("--source-root", type=Path, default=DEFAULT_SOURCE_ROOT,
                    help="tree whose `# nosec` markers must match the register's bandit entries")
    args = ap.parse_args(argv)
    today = args.today or dt.datetime.now(dt.timezone.utc).date()
    if args.command == "fingerprints":
        sites, problems = current_sites(args.source_root)
        for site in sites:
            print(f"{site['id']} {site['path']}:{site['line']} symbol={site['symbol']} "
                  f"fingerprint={site['fingerprint']}")
        for problem in problems:
            print(f"::error::{problem}", file=sys.stderr)
        return EXIT_INVALID if problems else 0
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
        print(f"scanner exceptions: {len(entries)} valid pip-audit entr"
              f"{'y' if len(entries) == 1 else 'ies'} in {args.file}")
        for e in entries:
            print(f"  {e['id']} ({e['package']}) owner={e['owner']} expires={e['expires']}")
        pending = unapproved(bandit, today)
        if pending:
            # Fail closed: a recorded exception that nobody has approved is not an exception.
            print("::error::Bandit exceptions are recorded but NOT APPROVED - the scan fails until "
                  "each one is approved by a named person or its finding is fixed\n"
                  + "\n".join(pending), file=sys.stderr)
            return EXIT_NOT_APPROVED
        return 0
    for e in entries:
        print(f"--ignore-vuln {e['id']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
