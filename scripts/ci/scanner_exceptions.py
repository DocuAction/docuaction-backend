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
               A marker is accepted only on a module-level `NAME = value`
               that is the only binding of NAME, and only when every name the
               statement reads (followed transitively) is bound exactly once
               in the same file by a plain module-level assignment or def, is
               a builtin, or is a standard-library module bound by a plain
               `import x`. Anything else (augmented assignment, unpacking, a
               conditional / loop / with / try binding, a redefinition, a
               `global`, a class, any other import) is refused: the statement
               must be restructured or fixed, not excepted.

  ONE MARKER   The marker must be the whole comment and the only marker in
               it. Bandit honours the first marker in a comment, so a second
               one, or another rule first, is rejected.

  UNGOVERNED   A Bandit configuration that skips tests or excludes paths
               fails validation, and so does every inline Semgrep suppression
               under app/ or scripts/ except the one governed form below. Both
               .py and .pyw files are checked.

  SEMGREP      One inline Semgrep suppression form is accepted, and only with
               a `semgrep` entry in the register:

                   <code>  # SGX-NN: <reason> | <keyword>: <full.rule.id>

               where <keyword> is Semgrep's own inline keyword, spelled in
               full. The rule id is the LAST thing on the line (Semgrep reads
               everything after the keyword as rule ids), it must be the
               complete dotted id recorded in the entry (Semgrep would also
               accept a short suffix; this script does not), and the comment
               must be the whole comment with the keyword appearing once on
               the line. The marked statement must be a one-line statement
               with code before the comment (a comment on its own line would
               also act on the next line), and it must be the LAST statement
               of an undecorated function defined once, directly at module
               level, in a .py file under app/ or scripts/. The fingerprint is
               the whole function (normalised as above) plus every same-file
               definition it reads, with the same refusals as for Bandit
               sites, so any change to the function fails `validate` until it
               is re-reviewed. The entry carries purpose, justification,
               invalidated_by, compensating_controls, owner, recorded_on,
               expires (<= 90 days; renewal is the review) and the same
               APPROVAL rule: recorded but unapproved is exit 3.

  LIMITS       This script cannot tell who edited the register. A change that
               alters a statement, its fingerprint and nothing else while the
               entry still says "approved" passes; the control for that is
               review of every change to the register and to this script.
               pip_audit entries are not yet under the approval rule (the list
               is empty), and a missing register file means "no exceptions".
               A fingerprint covers one file: it cannot see a NEW caller that
               puts an excepted function to a different use, so a semgrep
               entry states what would invalidate it and reviewers check that.
               Only the PR Security Scan runs this script; any other workflow
               that runs Semgrep honours the inline keyword without it.

  COMPOSED     Bandit reports SQL text built with an f-string, `+`, `%` or
               `.format`; it does not report `"".join((a, b))`. A statement
               put together that way is NOT remediated and is NOT an
               exception: it is recorded. The register's `composed_statements`
               list names every such module constant (path, symbol,
               fingerprint), `validate` finds them all again in app/ and
               scripts/ and fails (exit 2) when one is new, gone, changed, not
               a module-level constant, built by a helper that is also called
               at request time, or reads a name that is not a module constant,
               builtin, standard-library module or module-level import. An
               imported fragment is hashed as its import line only, so each
               recorded statement's evaluated text is also pinned by
               tests/test_composed_sql_text_pins_2026_12_06.py. Detection is
               by shape (a string-literal or named separator joined over a
               tuple or list literal that looks like SQL, or `.replace` called
               on an upper-case name with the word SQL, CTE or STATEMENT in
               it). THE LIST IS NOT EXHAUSTIVE: a lower-case name, `re.sub`,
               `NAME.format(...)`, a join over a variable and any composition
               inside a function at request time are not detected, by Bandit
               or by this script. It records what was found; it does not prove
               that no other composed SQL exists.

  IGNORE FILES A scanner ignore, baseline or allowlist file anywhere in the
               repository (`.semgrepignore`, `.gitleaksignore`, a Gitleaks
               configuration, a Bandit / Semgrep / Gitleaks baseline, ...)
               fails validation: none is sanctioned. Inline Semgrep
               suppressions are looked for in EVERY file under app/ and
               scripts/, whatever its suffix.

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
_UNASSIGNED = re.compile(r"to be assigned|tbd|unassigned|pending|placeholder|unknown|n/a", re.I)
EXIT_INVALID, EXIT_NOT_APPROVED = 2, 3
_BANDIT_ID = re.compile(r"^BEX-(B\d{3})-\d{2,}$")
#: At least as wide as Bandit's own pattern (`#\s*nosec:?\s*...`, no word
#: boundary, any case): Bandit treats `# nosecx` or `#nosec_ok` as a blanket
#: suppression, so the validator must see them too and reject them.
_NOSEC = re.compile(r"#\s*nosec", re.I)
#: The only accepted spelling, and it must be the WHOLE comment: one rule, then
#: the register id and a reason. Bandit honours the first marker in a comment,
#: so the accepted marker has to be the first and the only one.
_NOSEC_MARKER = re.compile(r"#\s*nosec (B\d{3})\s+# (BEX-B\d{3}-\d{2,}): \S.{9,}")
_MARKER_WORD = re.compile(r"nosec", re.I)
#: Suffixes Bandit scans in a recursive run.
PYTHON_SUFFIXES = (".py", ".pyw")
#: Where the Semgrep step looks, and the file kinds checked there for an inline
#: Semgrep suppression (which nothing governs, so none is allowed).
SEMGREP_ROOTS = (Path("app"), Path("scripts"))
_SEMGREP_TEXT_SUFFIXES = PYTHON_SUFFIXES + (".yml", ".yaml", ".json", ".toml", ".cfg", ".ini", ".sh",
                                            ".sql", ".js", ".ts", ".html", ".txt", ".md")
_SEMGREP_SUPPRESSION_BYTES = re.compile(b"no" + b"sem", re.I)
_SEMGREP_SUPPRESSION = re.compile("no" + "sem", re.I)        # spelled in two parts on purpose
_BANDIT_NARROWING_KEYS = ("skips", "exclude", "exclude_dirs", "tests", "targets")
SEMGREP_REQUIRED = ("id", "rule", "path", "occurrences", "purpose", "justification", "invalidated_by",
                    "compensating_controls", "owner", "recorded_on", "expires", "sites")
_SEMGREP_ID = re.compile(r"^SGX-\d{2,}$")
#: A complete registry rule id: at least three dotted components. Semgrep also
#: honours a dotted suffix of an id; the governed form does not.
_SEMGREP_RULE = re.compile(r"^[a-z0-9][a-z0-9_-]*(\.[a-z0-9][a-z0-9_-]*){2,}$")
#: The only accepted spelling, and it must be the WHOLE comment. The rule id is
#: last because Semgrep reads everything after the keyword as rule ids.
_SEMGREP_MARKER = re.compile(r"# (SGX-\d{2,}): ([^#|]{10,}) \| " + "no" + "semgrep" + r": ([a-z0-9._-]+)")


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
    return _load_inline(path, today, "bandit")


def load_semgrep(path: Path, today: dt.date) -> List[Dict[str, Any]]:
    """Return the valid `semgrep` entries, or raise ExceptionFileError listing every problem.

    The key is optional (absent means no inline Semgrep suppression is sanctioned).
    """
    return _load_inline(path, today, "semgrep")


def _load_inline(path: Path, today: dt.date, key: str) -> List[Dict[str, Any]]:
    required = BANDIT_REQUIRED if key == "bandit" else SEMGREP_REQUIRED
    if not path.exists():
        return []
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ExceptionFileError(f"{path}: not valid JSON ({exc})") from exc
    entries = doc.get(key, []) if isinstance(doc, dict) else None
    if not isinstance(entries, list):
        raise ExceptionFileError(f"{path}: top-level key '{key}' must be a list")

    errors: List[str] = []
    seen = set()
    for n, e in enumerate(entries):
        where = f"{path} {key}[{n}]"
        if not isinstance(e, dict):
            errors.append(f"{where}: must be an object")
            continue
        missing = [k for k in required if not str(e.get(k) or "").strip()]
        if missing:
            errors.append(f"{where}: missing {', '.join(missing)}")
            continue
        if key == "bandit":
            m = _BANDIT_ID.match(str(e["id"]))
            if not m:
                errors.append(f"{where}: id '{e['id']}' is not of the form BEX-B608-01")
            elif m.group(1) != e["rule"]:
                errors.append(f"{where}: id '{e['id']}' does not match rule '{e['rule']}'")
        else:
            if not _SEMGREP_ID.match(str(e["id"])):
                errors.append(f"{where}: id '{e['id']}' is not of the form SGX-01")
            if not _SEMGREP_RULE.match(str(e["rule"])):
                errors.append(f"{where}: rule '{e['rule']}' is not a complete dotted Semgrep rule id")
            if not str(e["path"]).endswith(".py"):
                errors.append(f"{where}: path must be a .py file")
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
        for field in [k for k in required if k in ("purpose", "justification", "invalidated_by",
                                                   "compensating_controls")]:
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
    for py in sorted(p for p in root.rglob("*") if p.suffix in PYTHON_SUFFIXES and p.is_file()):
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
            m = _NOSEC_MARKER.fullmatch(comment.rstrip())
            if not m or len(_MARKER_WORD.findall(comment)) != 1:
                problems.append(f"{rel}:{line}: nosec marker must read "
                                f"'# nosec BXXX  # BEX-BXXX-NN: reason' (one rule, a register id, a reason) "
                                f"and be the whole comment, with no second marker")
                continue
            found.append((rel, line, m.group(1), m.group(2)))
    return found, problems


def _normalised(source: str, first: int, last: int) -> str:
    """Lines first..last of `source` without comments, blank lines or trailing
    whitespace. Text inside a string literal is kept as written, including blank
    lines and trailing spaces inside a multi-line string."""
    comments = collections.defaultdict(list)
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.COMMENT:
            comments[tok.start[0]].append(tok.start[1])
    out = []
    inside = _string_interior_lines(source)
    # Numbered as `ast` and `tokenize` number them: a line ends at a newline and
    # nowhere else. (`str.splitlines` also breaks at form feed, U+2028 and
    # others, which would move the hashed window off the statement.)
    for number, line in enumerate(source.split("\n"), start=1):
        if first <= number <= last:
            if number in inside:        # the line ends inside a string literal: its text counts
                out.append(line)
                continue
            if comments.get(number):
                line = line[:min(comments[number])]
            if line.strip():
                out.append(line.rstrip())
    return "\n".join(out)


def _string_interior_lines(source: str) -> set:
    """Numbers of the lines whose end lies inside a multi-line string literal."""
    inside: set = set()
    open_fstrings: List[int] = []       # Python 3.12 tokenises an f-string in parts
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        name = tokenize.tok_name.get(tok.type, "")
        if name.endswith("STRING_START"):
            open_fstrings.append(tok.start[0])
        elif name.endswith("STRING_END") and open_fstrings:
            inside.update(range(open_fstrings.pop(), tok.end[0]))
        elif tok.type == tokenize.STRING:
            inside.update(range(tok.start[0], tok.end[0]))
    return inside


_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
_PLAIN, _DEF, _STDLIB_IMPORT, _OTHER = "assignment", "def", "stdlib import", "other"


def _stored_names(target: ast.AST) -> List[str]:
    return [n.id for n in ast.walk(target) if isinstance(n, ast.Name)]


def _module_bindings(tree: ast.Module) -> Dict[str, List[Tuple[str, Any]]]:
    """Every way each name is bound in the module's own scope: name -> [(kind, node)].

    `kind` is "assignment" only for a statement directly in the module body of
    the form `NAME = value` (or `NAME: T = value`), "def" for a function defined
    directly in the module body, "stdlib import" for a plain `import x` of a
    standard-library module there, and "other" for everything else: augmented
    assignment, tuple unpacking, a binding inside if/for/while/with/try/match,
    a loop or `with ... as` or `except ... as` target, `del`, a walrus, a class,
    any other import, and a `global NAME` declared in any function.
    """
    out: Dict[str, List[Tuple[str, Any]]] = collections.defaultdict(list)
    stdlib = getattr(sys, "stdlib_module_names", frozenset())

    def visit(node: ast.AST, top: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out[node.name].append((_DEF if top else _OTHER, node))
            for inner in ast.walk(node):
                if isinstance(inner, ast.Global):
                    for name in inner.names:
                        out[name].append((_OTHER, inner))
            return
        if isinstance(node, ast.ClassDef):
            out[node.name].append((_OTHER, node))
            for inner in ast.walk(node):
                if isinstance(inner, ast.Global):
                    for name in inner.names:
                        out[name].append((_OTHER, inner))
            return
        if isinstance(node, ast.Assign):
            plain = top and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
            for target in node.targets:
                for name in _stored_names(target):
                    out[name].append((_PLAIN if plain else _OTHER, node))
        elif isinstance(node, ast.AnnAssign):
            plain = top and isinstance(node.target, ast.Name) and node.value is not None
            for name in _stored_names(node.target):
                out[name].append((_PLAIN if plain else _OTHER, node))
        elif isinstance(node, ast.AugAssign):
            for name in _stored_names(node.target):
                out[name].append((_OTHER, node))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                ok = top and alias.asname is None and alias.name.split(".")[0] in stdlib
                out[bound].append((_STDLIB_IMPORT if ok else _OTHER, node))
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                out[alias.asname or alias.name].append((_OTHER, node))
        elif isinstance(node, (ast.MatchAs, ast.MatchStar, ast.MatchMapping)):
            # `case x`, `case [*x]` and `case {**x}` bind a name held as a plain string
            captured = node.rest if isinstance(node, ast.MatchMapping) else node.name
            if captured:
                out[captured].append((_OTHER, node))
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                for name in _stored_names(target):
                    out[name].append((_OTHER, node))
        # Any other Store in this scope: loop / with / except / walrus / match targets.
        for field, value in ast.iter_fields(node):
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Delete)) and field in ("targets", "target"):
                continue
            for child in (value if isinstance(value, list) else [value]):
                if not isinstance(child, ast.AST):
                    continue
                if isinstance(child, ast.Name) and isinstance(child.ctx, (ast.Store, ast.Del)):
                    out[child.id].append((_OTHER, node))
                elif isinstance(child, ast.ExceptHandler) and child.name:
                    out[child.name].append((_OTHER, child))
                    visit(child, False)
                elif isinstance(child, ast.Lambda):
                    continue
                elif isinstance(child, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                    # its loop variables live in its own scope; a walrus inside does not
                    for inner in ast.walk(child):
                        if isinstance(inner, ast.NamedExpr):
                            out[inner.target.id].append((_OTHER, inner))
                else:
                    visit(child, False)

    for statement in tree.body:
        visit(statement, True)
    return out


def _free_names(node: ast.AST) -> List[str]:
    """Every name `node` reads; the caller separates the ones it binds itself."""
    return sorted({n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)})


def _local_names(node: ast.AST) -> set:
    """Names bound inside `node` (parameters, assignments, loop and comprehension
    variables, nested defs), for a function; comprehension variables otherwise."""
    local = set()
    for inner in ast.walk(node):
        if isinstance(inner, ast.arg):
            local.add(inner.arg)
        elif isinstance(inner, ast.Name) and isinstance(inner.ctx, (ast.Store, ast.Del)):
            local.add(inner.id)
        elif isinstance(inner, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and inner is not node:
            local.add(inner.name)
        elif isinstance(inner, ast.ExceptHandler) and inner.name:
            local.add(inner.name)
    return local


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
    bindings = _module_bindings(tree)
    targets = [t.id for t in getattr(best, "targets", []) if isinstance(t, ast.Name)]
    if isinstance(best, ast.AnnAssign) and isinstance(best.target, ast.Name):
        targets = [best.target.id]
    symbol = targets[0] if len(targets) == 1 else None
    if symbol is None or bindings.get(symbol) != [(_PLAIN, best)]:
        # Only a module-level `NAME = value`, bound once, can be an excepted
        # site. Inside a function a fragment built on an earlier line would be
        # outside the fingerprint, so such a marker is refused, not half-covered.
        raise ValueError("marker is not on a module-level assignment that is the only binding of its name")
    return symbol, _fingerprint(source, bindings, best, symbol)


def _fingerprint(source: str, bindings: Dict[str, List[Tuple[str, Any]]], best: ast.stmt, symbol: str,
                 import_leaves: Any = None, closure: Any = None) -> str:
    """SHA-256 over `best` and, transitively, every same-file definition it reads.
    Raises ValueError for a name that is not bound once and plainly.

    `import_leaves` (composed statements only) is the module body: a name bound
    once by a module-level import is then accepted, and the import statement's
    text is hashed in place of the definition, which lives in another file.
    `closure`, when given, receives every name followed."""
    import builtins
    parts = [("", _normalised(source, *_span(best)))]
    seen, queue = {symbol}, [best]
    while queue:
        node = queue.pop()
        is_def = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        local = _local_names(node) - ({symbol} if node is best else set())
        for name in _free_names(node):
            if name in seen:
                continue
            bound = bindings.get(name, [])
            if name in local:
                # Bound inside the statement or function itself. Fine unless the
                # module binds the same name too: then which one is read depends
                # on scoping this script does not model.
                if bound and not (is_def and name == node.name):
                    raise ValueError(f"'{name}' is bound both inside the definition and at module level")
                continue
            if not bound:
                if hasattr(builtins, name):
                    continue
                raise ValueError(f"'{name}' is not defined in this file")
            if (import_leaves is not None and len(bound) == 1
                    and isinstance(bound[0][1], (ast.Import, ast.ImportFrom))
                    and any(bound[0][1] is top for top in import_leaves)):
                seen.add(name)
                parts.append((name, _normalised(source, *_span(bound[0][1]))))
                continue
            if len(bound) != 1 or bound[0][0] == _OTHER:
                raise ValueError(
                    f"'{name}' is not bound by exactly one plain module-level assignment or def in this "
                    f"file ({len(bound)} binding(s): augmented, unpacked, conditional, loop, with, try, "
                    f"global, class and imported bindings are refused)")
            seen.add(name)
            kind, definition = bound[0]
            if kind == _STDLIB_IMPORT:
                continue                    # a standard-library module, bound once by `import x`
            parts.append((name, _normalised(source, *_span(definition))))
            queue.append(definition)
    digest = hashlib.sha256()
    for name, text_ in [parts[0]] + sorted(parts[1:]):
        digest.update(f"\x00{name}\x00{text_}".encode("utf-8"))
    if closure is not None:
        closure.update(seen)
    return digest.hexdigest()


_SQL_WORDS = re.compile(r"\b(SELECT|INSERT INTO|UPDATE|DELETE FROM|WITH|FROM|WHERE|ORDER BY|LIMIT)\b")
_SQL_NAME = re.compile(r"SQL|CTE|QUERY|STATEMENT", re.I)
_SQL_CONSTANT = re.compile(r"(^|_)(SQL|CTE|STATEMENT)(_|$)")      # an upper-case constant name


def composed_sites(source: str) -> Tuple[Dict[str, str], List[str]]:
    """Module constants whose SQL text is put together with `str.join` or
    `str.replace`: ({name: fingerprint}, [problems]).

    Bandit reports SQL built with an f-string, `+`, `%` or `.format`; it does
    not report `"".join((a, b))` or `A_SQL.replace(x, y)`. Such a statement is therefore governed here
    instead: it must be a module-level `NAME = ...` bound once (a mapping of
    statements counts), or come from a module-level helper that is only ever
    called from such assignments, and every name it reads must be a module
    constant, a builtin, a standard-library module or a module-level import.
    The register lists each one with its fingerprint.
    """
    tree = ast.parse(source)
    parent: Dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parent[child] = node
    bindings = _module_bindings(tree)
    problems: List[str] = []

    def top_of(node: ast.AST) -> Tuple[ast.AST, bool]:
        """(module-level statement holding `node`, whether a nested scope lies between)."""
        nested = False
        while parent.get(node) is not tree:
            node = parent[node]
            if isinstance(node, _SCOPES) and parent.get(node) is not tree:
                nested = True
            elif isinstance(node, ast.Lambda):
                nested = True
        return node, nested

    def constant_target(statement: ast.AST) -> Any:
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1 \
                and isinstance(statement.targets[0], ast.Name):
            name = statement.targets[0].id
        elif isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name):
            name = statement.target.id
        else:
            return None
        return name if bindings.get(name) == [(_PLAIN, statement)] else None

    symbols: Dict[str, ast.AST] = {}
    helpers: Dict[str, ast.AST] = {}
    for node in ast.walk(tree):
        joined = (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "join"
                  and (isinstance(node.func.value, ast.Name)          # a named separator: SEP.join((...))
                       or (isinstance(node.func.value, ast.Constant) and isinstance(node.func.value.value, str)))
                  and node.args and isinstance(node.args[0], (ast.Tuple, ast.List)))
        # `SQL_NAME.replace(placeholder, fragment)`: the other spelling Bandit does not report
        replaced = (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "replace" and isinstance(node.func.value, ast.Name)
                    and bool(_SQL_CONSTANT.search(node.func.value.id)))
        if not (joined or replaced):
            continue
        literal = " ".join(c.value for c in ast.walk(node) if isinstance(c, ast.Constant) and isinstance(c.value, str))
        names = [c.id for c in ast.walk(node) if isinstance(c, ast.Name)]
        if not (_SQL_WORDS.search(literal) or any(_SQL_NAME.search(n) for n in names)):
            continue
        top, nested = top_of(node)
        name = None if nested else constant_target(top)
        if name is not None:
            symbols[name] = top
        elif (not nested and isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)) and not top.decorator_list
              and bindings.get(top.name) == [(_DEF, top)]):
            helpers[top.name] = top
        else:
            problems.append(f"{node.lineno}: SQL text is joined outside a module-level constant "
                            f"(or a module-level helper that only such constants call)")
    for helper in sorted(helpers):
        uses = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == helper]
        if not uses:
            problems.append(f"{helpers[helper].lineno}: helper '{helper}' joins SQL text and nothing uses it")
        for use in uses:
            top, nested = top_of(use)
            name = None if nested else constant_target(top)
            if name is None:
                problems.append(f"{use.lineno}: helper '{helper}' joins SQL text and is used outside a "
                                f"module-level constant, so its result is not fixed at import")
            else:
                symbols[name] = top
    out: Dict[str, str] = {}
    for name in sorted(symbols):
        try:
            out[name] = _fingerprint(source, bindings, symbols[name], name, import_leaves=tree.body)
        except ValueError as exc:
            problems.append(f"{symbols[name].lineno}: cannot fingerprint composed statement '{name}' ({exc})")
    return out, problems


def find_composed_statements(roots=SEMGREP_ROOTS) -> Tuple[List[Dict[str, str]], List[str]]:
    """Every composed SQL constant under `roots`: ([{path, symbol, fingerprint}], [problems])."""
    found: List[Dict[str, str]] = []
    problems: List[str] = []
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(p for p in root.rglob("*") if p.is_file() and p.suffix in PYTHON_SUFFIXES):
            if "__pycache__" in path.parts:
                continue
            rel = f"{root.name}/{path.relative_to(root).as_posix()}"
            try:
                source = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                problems.append(f"{rel}: unreadable; cannot check for composed SQL statements")
                continue
            # The method name alone: comments, brackets and line breaks may stand
            # between it and the call.
            if not re.search(r"\b(join|replace)\b", source):
                continue
            try:
                sites, issues = composed_sites(source)
            except SyntaxError as exc:
                problems.append(f"{rel}: cannot parse ({exc.msg}); cannot check for composed SQL statements")
                continue
            problems += [f"{rel}:{issue}" for issue in issues]
            found += [{"path": rel, "symbol": s, "fingerprint": f} for s, f in sites.items()]
    return found, problems


def load_composed(path: Path) -> List[Dict[str, str]]:
    """The register's `composed_statements` list (absent means none), or raise."""
    if not path.exists():
        return []
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ExceptionFileError(f"{path}: not valid JSON ({exc})") from exc
    entries = doc.get("composed_statements", []) if isinstance(doc, dict) else None
    if not isinstance(entries, list) or not all(
            isinstance(e, dict) and str(e.get("path") or "").strip() and str(e.get("symbol") or "").strip()
            and _SHA256.match(str(e.get("fingerprint") or "")) for e in entries):
        raise ExceptionFileError(f"{path}: 'composed_statements' must be a list of {{path, symbol, fingerprint}} "
                                 f"with 64-character lowercase SHA-256 fingerprints")
    keys = [(e["path"], e["symbol"]) for e in entries]
    if len(set(keys)) != len(keys):
        raise ExceptionFileError(f"{path}: duplicate composed_statements entry")
    return entries


def check_composed_statements(entries: List[Dict[str, str]], roots=SEMGREP_ROOTS) -> None:
    """Raise ExceptionFileError unless the composed SQL constants in the code and
    the register's list are the same set with the same fingerprints."""
    found, errors = find_composed_statements(roots)
    recorded = {(e["path"], e["symbol"]): e["fingerprint"] for e in entries}
    for site in found:
        want = recorded.pop((site["path"], site["symbol"]), None)
        if want is None:
            errors.append(f"{site['path']}: composed SQL statement '{site['symbol']}' is not in the register's "
                          f"composed_statements list - review it, pin its text, then record it")
        elif want != site["fingerprint"]:
            errors.append(f"{site['path']}: composed SQL statement '{site['symbol']}' CHANGED since it was "
                          f"recorded (fingerprint {site['fingerprint'][:12]}..., register {want[:12]}...) - "
                          f"re-read it and what it is built from, then record the new fingerprint")
    for path, symbol in sorted(recorded):
        errors.append(f"{path}: the register lists composed SQL statement '{symbol}', which the code no longer has")
    if errors:
        raise ExceptionFileError("\n".join(errors))


def semgrep_site_fingerprint(source: str, line: int) -> Tuple[str, str]:
    """(function name, fingerprint) for a governed Semgrep marker on `line`.

    Accepted only when the line holds one whole one-line statement that is the
    last statement of an undecorated function defined once, directly at module
    level. The fingerprint covers that whole function and what it reads.
    """
    tree = ast.parse(source)
    owner = None
    for node in tree.body:
        if node.lineno <= line <= (node.end_lineno or node.lineno):
            owner = node
    if not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
        raise ValueError("marker is not inside a function defined directly at module level")
    if owner.decorator_list:
        raise ValueError(f"function '{owner.name}' is decorated")
    bindings = _module_bindings(tree)
    if bindings.get(owner.name) != [(_DEF, owner)]:
        raise ValueError(f"function '{owner.name}' is not the only binding of its name")
    last = owner.body[-1]
    if not (last.lineno == line == (last.end_lineno or last.lineno)):
        raise ValueError(f"marker is not on a one-line statement that is the last statement of '{owner.name}'")
    if isinstance(last, _SCOPES) or any(isinstance(n, ast.stmt) for n in ast.walk(last) if n is not last):
        raise ValueError("marked statement is not a simple statement")
    return owner.name, _fingerprint(source, bindings, owner, owner.name)


def semgrep_roots(source_root: Path) -> Tuple[Path, ...]:
    """The trees the Semgrep step scans: the source root and the `scripts`
    directory beside it (`app` and `scripts` in the workflow)."""
    return source_root, source_root.parent / "scripts"


def find_semgrep_markers(roots=SEMGREP_ROOTS) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Every inline Semgrep suppression under `roots`: ([governed sites], [problems]).

    Semgrep honours its keyword anywhere on a line (a string literal included),
    so every line of every scanned text file is checked. A line is a governed
    site only in the one form the module docstring describes; anything else is
    a problem.
    """
    found: List[Dict[str, Any]] = []
    problems: List[str] = []
    refusal = "inline Semgrep suppression is not governed by the register and is not allowed"
    for root in roots:
        if not root.is_dir():
            continue
        # Every file, whatever its suffix (or none): Semgrep's generic rules read
        # any text file, so a suppression in a .css or extensionless file counts.
        for path in sorted(p for p in root.rglob("*") if p.is_file()):
            if "__pycache__" in path.parts or path.suffix == ".pyc":
                continue
            rel = f"{root.name}/{path.relative_to(root).as_posix()}"
            try:
                data = path.read_bytes()
            except OSError:
                problems.append(f"{rel}: unreadable; cannot check for inline Semgrep suppressions")
                continue
            if not _SEMGREP_SUPPRESSION_BYTES.search(data):
                continue
            try:
                # as `Path.read_text` would give it: universal newlines
                text_ = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
            except UnicodeDecodeError:
                problems.append(f"{rel}: {refusal} (the file holds the suppression keyword and is not valid UTF-8)")
                continue
            comments: Dict[int, List[Tuple[int, str]]] = collections.defaultdict(list)
            if path.suffix == ".py":
                try:
                    for tok in tokenize.generate_tokens(io.StringIO(text_).readline):
                        if tok.type == tokenize.COMMENT:
                            comments[tok.start[0]].append((tok.start[1], tok.string))
                except (tokenize.TokenError, SyntaxError):
                    comments.clear()
            for number, line in enumerate(text_.split("\n"), start=1):
                if not _SEMGREP_SUPPRESSION.search(line):
                    continue
                here = comments.get(number, [])
                m = _SEMGREP_MARKER.fullmatch(here[0][1].rstrip()) if len(here) == 1 else None
                if (m is None or not _SEMGREP_RULE.match(m.group(3))
                        or len(_SEMGREP_SUPPRESSION.findall(line)) != 1
                        or not re.search(r"[A-Za-z0-9]", line[:here[0][0]])):
                    problems.append(f"{rel}:{number}: {refusal} (the one accepted form is "
                                    f"'<code>  # SGX-NN: reason | <keyword>: <full.rule.id>', as the whole "
                                    f"comment, once on the line, after code)")
                    continue
                try:
                    symbol, fingerprint = semgrep_site_fingerprint(text_, number)
                except (SyntaxError, ValueError) as exc:
                    problems.append(f"{rel}:{number}: {refusal}: cannot fingerprint the marked statement ({exc})")
                    continue
                found.append({"path": rel, "line": number, "rule": m.group(3), "id": m.group(1),
                              "symbol": symbol, "fingerprint": fingerprint})
    return found, problems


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
                            f"module-level assignment whose every name is defined once, plainly, in "
                            f"the same file can carry a governed nosec marker")
            continue
        out.append({"path": rel, "line": line, "rule": rule, "id": ex_id,
                    "symbol": symbol, "fingerprint": fingerprint})
    return out, problems


#: File names that make a scanner skip paths or findings. None is sanctioned.
_SCANNER_IGNORE_FILE = re.compile(
    r"^(\.sem[g]repignore|\.gitleaksignore|\.trivyignore|\.snyk"
    r"|\.?gitleaks(\..*)?\.(toml|ya?ml|json)"
    r"|\.?(bandit|sem[g]rep|gitleaks|pip[-_]?audit)[-_.]?(baseline|ignore|allowlist|whitelist).*)$", re.I)
_PRUNED_DIRS = (".git", "node_modules", "__pycache__", ".venv", "venv", ".tox", ".mypy_cache", ".pytest_cache")


def scanner_ignore_files(repo_root: Path, registered=()) -> List[str]:
    """Scanner ignore, baseline and allowlist files anywhere under `repo_root`
    (nested ones included) that the register does not name. Each is a problem."""
    import os
    problems: List[str] = []
    allowed = {Path(str(r)).as_posix() for r in registered}
    for folder, dirs, files in os.walk(repo_root):
        dirs[:] = sorted(d for d in dirs if d not in _PRUNED_DIRS and not d.startswith((".venv", "pydeps")))
        for name in sorted(files):
            if _SCANNER_IGNORE_FILE.match(name):
                rel = (Path(folder) / name).relative_to(repo_root).as_posix()
                if rel not in allowed:
                    problems.append(f"{rel}: scanner ignore / baseline / allowlist file is not registered and is "
                                    f"not allowed (it makes a scanner skip paths or findings)")
    return problems


def ungoverned_suppressions(source_root: Path, roots=None) -> List[str]:
    """Ways of silencing a scanner that the register does not govern.

    - an inline Semgrep suppression in a path the Semgrep step scans, unless it
      is in the one governed form (those are checked against the register by
      `check_semgrep_markers`);
    - a Bandit configuration (`.bandit`, or a [bandit] / [tool.bandit] section in
      setup.cfg, tox.ini or pyproject.toml) that skips tests or excludes paths.
    None is sanctioned, so each one fails validation.
    """
    problems: List[str] = list(find_semgrep_markers(roots or semgrep_roots(source_root))[1])
    if source_root.is_dir():
        problems += scanner_ignore_files(source_root.parent)
    places = {source_root, source_root.parent}
    candidates = [p for place in places if place.is_dir() for p in place.rglob(".bandit")
                  if ".git" not in p.parts and "node_modules" not in p.parts] if source_root.is_dir() else []
    for place in places:
        candidates += [place / name for name in ("setup.cfg", "tox.ini", "pyproject.toml", "bandit.yaml",
                                                 "bandit.yml", ".bandit.yaml", ".bandit.yml")]
    for path in sorted({p for p in candidates if p.is_file()}):
        try:
            body = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            problems.append(f"{path.as_posix()}: unreadable; cannot check it for Bandit skips or excludes")
            continue
        if path.name in ("setup.cfg", "tox.ini"):
            section = re.search(r"(?ms)^\[bandit\]\s*$(.*?)(?=^\[|\Z)", body)
            body = section.group(1) if section else ""
        elif path.name == "pyproject.toml":
            section = re.search(r"(?ms)^\[tool\.bandit[^\]]*\]\s*$(.*?)(?=^\[|\Z)", body)
            body = section.group(1) if section else ""
        keys = [k for k in _BANDIT_NARROWING_KEYS
                if re.search(rf"(?mi)^\s*{k}\s*[:=]", body)]
        if keys:
            problems.append(f"{path.as_posix()}: Bandit configuration narrows the scan ({', '.join(keys)}); "
                            f"skips and excludes are not allowed outside the register")
    return problems


def check_bandit_markers(entries: List[Dict[str, Any]], root: Path) -> None:
    """Raise ExceptionFileError unless inline markers and register entries agree exactly,
    including the fingerprint of every marked statement."""
    if not root.is_dir():
        if entries:
            raise ExceptionFileError(f"source root '{root}' not found, but the register has bandit entries")
        return
    found, errors = current_sites(root)
    _check_sites(entries, found, errors, "bandit", "nosec")


def check_semgrep_markers(entries: List[Dict[str, Any]], roots=SEMGREP_ROOTS) -> None:
    """Raise ExceptionFileError unless governed Semgrep markers and `semgrep`
    entries agree exactly: id, complete rule id, file, count, function, fingerprint."""
    found, _ = find_semgrep_markers(roots)        # the problems are reported by ungoverned_suppressions
    _check_sites(entries, found, [], "semgrep", "Semgrep marker")


def _check_sites(entries, found, errors, kind, word) -> None:
    by_id = {e["id"]: e for e in entries}
    used: Dict[str, List[Dict[str, Any]]] = collections.defaultdict(list)
    for site in found:
        rel, line, rule, ex_id = site["path"], site["line"], site["rule"], site["id"]
        e = by_id.get(ex_id)
        if e is None:
            errors.append(f"{rel}:{line}: {word} cites {ex_id}, which is not in the register")
            continue
        if rule != e["rule"]:
            errors.append(f"{rel}:{line}: {word} {rule} cites {ex_id}, which covers {e['rule']}")
        if rel != str(e["path"]):
            errors.append(f"{rel}:{line}: {word} cites {ex_id}, which covers {e['path']}")
        used[ex_id].append(site)
    for e in entries:
        sites = used.get(e["id"], [])
        if len(sites) != e["occurrences"]:
            errors.append(f"{kind} entry {e['id']}: register records {e['occurrences']} marker(s) in "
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
            errors.append(f"{kind} entry {e['id']}: reviewed site '{symbol}' has no marker in {e['path']}")
    if errors:
        raise ExceptionFileError("\n".join(errors))


def unapproved(entries: List[Dict[str, Any]], today: dt.date, kind: str = "bandit") -> List[str]:
    """One line per entry that is not explicitly, completely approved."""
    out = []
    for e in entries:
        status = e.get("approval_status")
        named = e.get("approved_by")
        who = named.strip() if isinstance(named, str) else ""      # `true` is not a person
        if status != APPROVED:
            out.append(f"{kind} entry {e['id']}: NOT APPROVED (approval_status="
                       f"{status if isinstance(status, str) and status else 'not recorded'!r}; "
                       f"only the exact value '{APPROVED}' counts)")
            continue
        if len(who) < 3 or _UNASSIGNED.search(who):
            out.append(f"{kind} entry {e['id']}: NOT APPROVED (approved_by does not name a person)")
            continue
        if _UNASSIGNED.search(str(e.get("owner") or "")):
            out.append(f"{kind} entry {e['id']}: NOT APPROVED (owner is still a placeholder: an approved "
                       f"exception needs a named accountable owner)")
            continue
        try:
            when = dt.date.fromisoformat(str(e.get("approved_on")))
        except ValueError:
            out.append(f"{kind} entry {e['id']}: NOT APPROVED (approved_on is not an ISO date)")
            continue
        if when > today:
            out.append(f"{kind} entry {e['id']}: NOT APPROVED (approved_on is in the future)")
        elif e.get("recorded_on") and when < dt.date.fromisoformat(str(e["recorded_on"])):
            out.append(f"{kind} entry {e['id']}: NOT APPROVED (approved_on is before recorded_on: the "
                       f"approval predates what it approves)")
    return out


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=["validate", "pip-audit-args", "fingerprints", "composed"])
    ap.add_argument("--file", type=Path, default=DEFAULT_FILE)
    ap.add_argument("--today", type=dt.date.fromisoformat, default=None)
    ap.add_argument("--source-root", type=Path, default=DEFAULT_SOURCE_ROOT,
                    help="tree whose `# nosec` markers must match the register's bandit entries")
    args = ap.parse_args(argv)
    today = args.today or dt.datetime.now(dt.timezone.utc).date()
    if args.command == "composed":
        sites, problems = find_composed_statements(semgrep_roots(args.source_root))
        for site in sites:
            print(f"{site['path']} symbol={site['symbol']} fingerprint={site['fingerprint']}")
        for problem in problems:
            print(f"::error::{problem}", file=sys.stderr)
        return EXIT_INVALID if problems else 0
    if args.command == "fingerprints":
        sites, problems = current_sites(args.source_root)
        more, _ = find_semgrep_markers(semgrep_roots(args.source_root))     # problems are `validate`'s to report
        for site in sites + more:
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
            semgrep = load_semgrep(args.file, today)
            ungoverned = ungoverned_suppressions(args.source_root)
            if ungoverned:
                raise ExceptionFileError("\n".join(ungoverned))
            check_bandit_markers(bandit, args.source_root)
            check_semgrep_markers(semgrep, semgrep_roots(args.source_root))
            composed = load_composed(args.file)
            check_composed_statements(composed, semgrep_roots(args.source_root))
        except ExceptionFileError as exc:
            print(f"::error::invalid scanner register (entries vs inline markers and composed statements)\n{exc}",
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
        print(f"scanner exceptions: {len(semgrep)} valid Semgrep entr"
              f"{'y' if len(semgrep) == 1 else 'ies'} covering "
              f"{sum(e['occurrences'] for e in semgrep)} inline marker(s) under "
              f"{' and '.join(str(r) for r in semgrep_roots(args.source_root))}")
        for e in semgrep:
            print(f"  {e['id']} {e['path']} x{e['occurrences']} owner={e['owner']} expires={e['expires']}")
        print(f"scanner exceptions: {len(composed)} composed SQL statement(s) recorded and unchanged "
              f"(not exceptions: built with str.join or str.replace from constants, which Bandit does not "
              f"report). This list is NOT exhaustive: other spellings and request-time composition are not detected.")
        pending = (unapproved(bandit, today) + unapproved(semgrep, today, "semgrep")
                   + unapproved(entries, today, "pip_audit"))
        if pending:
            # Fail closed: a recorded exception that nobody has approved is not an exception.
            print("::error::scanner exceptions are recorded but NOT APPROVED - the scan fails until "
                  "each one is approved by a named person or its finding is fixed\n"
                  + "\n".join(pending), file=sys.stderr)
            return EXIT_NOT_APPROVED
        return 0
    for e in entries:
        print(f"--ignore-vuln {e['id']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
