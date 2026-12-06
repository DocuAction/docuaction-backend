#!/usr/bin/env python
"""Migration compatibility on a DISPOSABLE database: empty -> head -> down -> head.

Runs only against the database named by DATABASE_URL, and refuses to run unless that
URL points at a loopback host. It is a CI check for a throwaway PostgreSQL service; it
is not a deployment tool and must never be aimed at a shared server.

WHAT IT PROVES
    1. The migration chain has exactly ONE head.
    2. `alembic upgrade head` succeeds from an EMPTY database and lands on that head.
    3. Each of the newest --steps revisions whose downgrade() claims to be reversible
       really downgrades to its parent (walking down from head, stopping at the first
       revision that does not claim reversibility), on an empty database.
    4. `alembic upgrade head` succeeds again afterwards and lands on the same head.
    5. With --compare-schema: `pg_dump --schema-only` at head is identical before and
       after the round trip (tables, indexes, triggers, owners, grants).

WHAT "CLAIMS REVERSIBILITY" MEANS
    downgrade() contains at least one statement other than a docstring, `pass`, or an
    unconditional `raise`. A downgrade that only raises is an honest "irreversible" and
    is reported, not executed. A downgrade that refuses when its table holds rows still
    claims reversibility for an empty table, which is what this database is.

WHAT IT DOES NOT PROVE
    Anything about data: locking, duration or data preservation on a populated
    database. Empty-database DDL only.
"""
from __future__ import annotations

import argparse
import ast
import inspect
import os
import subprocess
import sys
from urllib.parse import urlparse

from alembic.config import Config
from alembic.script import ScriptDirectory

LOOPBACK = {"127.0.0.1", "localhost", "::1", "postgres"}


def claims_reversibility(revision) -> bool:
    fn = getattr(revision.module, "downgrade", None)
    if fn is None:
        return False
    body = ast.parse(inspect.getsource(fn).lstrip()).body[0].body
    for stmt in body:
        if isinstance(stmt, ast.Pass) or isinstance(stmt, ast.Raise):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
            continue
        return True
    return False


def alembic(*args: str) -> str:
    print(f"$ alembic {' '.join(args)}", flush=True)
    proc = subprocess.run([sys.executable, "-m", "alembic", *args], text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    print(proc.stdout, flush=True)
    if proc.returncode != 0:
        print(f"::error::alembic {' '.join(args)} exited {proc.returncode}")
        sys.exit(1)
    return proc.stdout


def current() -> str:
    out = alembic("current")
    revs = [line.split()[0] for line in out.splitlines()
            if line.strip() and not line.startswith(("INFO", "WARNING", "$")) and line[:1].isalnum()]
    return ",".join(revs)


def schema_dump(path: str) -> str:
    """pg_dump --schema-only of the disposable database (owners and grants included)."""
    url = os.environ["DATABASE_URL"].replace("+asyncpg", "")
    proc = subprocess.run(["pg_dump", "--schema-only", "--dbname", url], text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        print(f"::error::pg_dump failed: {proc.stderr.strip()[:500]}")
        sys.exit(1)
    # pg_dump >= 17.6 emits a random \restrict token per run; drop the volatile lines.
    volatile = ("-- Dumped", "\\restrict", "\\unrestrict")
    text = "\n".join(line for line in proc.stdout.splitlines() if not line.startswith(volatile))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return text


def expect(actual: str, wanted: str, what: str) -> None:
    if actual != wanted:
        print(f"::error::{what}: alembic_version is {actual!r}, expected {wanted!r}")
        sys.exit(1)
    print(f"ok: {what}: at {actual}", flush=True)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--steps", type=int, default=3, help="how many of the newest revisions to round-trip")
    ap.add_argument("--compare-schema", action="store_true",
                    help="pg_dump the schema at head before and after the round trip and fail on any difference")
    args = ap.parse_args(argv)

    host = urlparse(os.environ.get("DATABASE_URL", "").replace("+asyncpg", "")).hostname
    if host not in LOOPBACK:
        print(f"::error::refusing to run: DATABASE_URL host {host!r} is not a disposable loopback service")
        return 1

    script = ScriptDirectory.from_config(Config("alembic.ini"))
    heads = script.get_heads()
    if len(heads) != 1:
        print(f"::error::the migration chain has {len(heads)} heads, expected exactly 1: {heads}")
        return 1
    head = heads[0]
    print(f"ok: single head {head}; {len(list(script.walk_revisions()))} revisions in the chain", flush=True)

    plan, rev = [], script.get_revision(head)
    while rev is not None and len(plan) < args.steps:
        down = rev.down_revision
        if not claims_reversibility(rev):
            print(f"::notice::{rev.revision} does not claim reversibility (downgrade only raises/passes); "
                  "the round trip stops above it")
            break
        if down is None or isinstance(down, (tuple, list)):
            print(f"::notice::{rev.revision} is a base or merge revision; the round trip stops above it")
            break
        plan.append((rev.revision, down))
        rev = script.get_revision(down)
    if not plan:
        print("::error::the newest revision does not claim reversibility; nothing was round-tripped")
        return 1

    alembic("upgrade", "head")
    expect(current(), head, "upgrade head from an empty database")
    before = schema_dump("schema-at-head-before.sql") if args.compare_schema else ""
    for revision, down in plan:
        alembic("downgrade", down)
        expect(current(), down, f"downgrade of {revision}")
    alembic("upgrade", "head")
    expect(current(), head, "upgrade head after the downgrade(s)")
    if args.compare_schema:
        after = schema_dump("schema-at-head-after.sql")
        if before != after:
            import difflib
            diff = list(difflib.unified_diff(before.splitlines(), after.splitlines(), "before", "after", lineterm=""))
            for line in diff[:200]:
                print(line)
            print(f"::error::the schema at head differs after downgrade + upgrade ({len(diff)} diff lines); "
                  "a downgrade or upgrade in the newest revisions is not symmetric")
            return 1
        print(f"ok: schema at head is identical before and after the round trip ({len(before.splitlines())} lines)")
    print(f"ok: round-tripped {len(plan)} revision(s): " + ", ".join(r for r, _ in plan))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
