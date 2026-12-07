"""Checks for the image SBOM workflow (.github/workflows/image-sbom.yml), 2026-12-06.

The workflow builds the backend container image on the runner, has Syft write an
SBOM from that image and has Grype scan the SBOM. This script holds the parts
that decide pass or fail, so they can be unit-tested without Docker:

  sbom        the SBOM is not empty, carries operating-system packages, agrees
              with `pip list` taken inside the same image, and does not contain
              the packages that were removed on purpose
  gate        HIGH/CRITICAL findings that have a fixed version fail the job
              unless a reviewed entry in .github/security-exceptions.json covers
              them (the register scripts/ci/scanner_exceptions.py validates)
  provenance  writes an UNSIGNED build record (who built what from which commit)

Nothing here downloads, pushes or suppresses anything. A file that is missing,
unreadable or of an unexpected shape is an error (exit 2), never a pass.

Exit codes: 0 pass, 1 a check failed (findings / mismatch), 2 could not check.
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scanner_exceptions  # noqa: E402  (same directory; the existing register validator)

#: The committed manifest-level SBOM lists the 40 lines of requirements.txt. An
#: image SBOM that does not exceed that has not looked inside the image.
MANIFEST_COMPONENTS = 40

#: Removed on purpose (python-jose -> PyJWT, PyPDF2 -> pypdf). Their return,
#: direct or transitive, must be visible as a failure.
FORBIDDEN = ("python-jose", "ecdsa", "rsa", "pyasn1", "PyPDF2")

GATED_SEVERITIES = ("Critical", "High")
SEVERITY_ORDER = ("Critical", "High", "Medium", "Low", "Negligible", "Unknown")

#: A distribution pip itself can see: metadata directly inside a site-packages
#: directory. Anything deeper is a vendored copy, and Debian's dist-packages
#: belongs to a different interpreter; both are reported, not compared.
_TOP_LEVEL = re.compile(r"/site-packages/[^/]+\.(dist-info|egg-info)(/|$)")
_LOCATION_KEY = re.compile(r"^syft:location:\d+:path$")


class CheckError(Exception):
    """The check could not be carried out (exit 2)."""


def norm(name: str) -> str:
    """PEP 503 normalised distribution name."""
    return re.sub(r"[-_.]+", "-", str(name)).lower()


def norm_version(version: str) -> str:
    """Compare `2024.01.1` and `2024.1.1` as equal: pip prints the normalised form,
    package metadata may carry the raw one."""
    return ".".join(str(int(p)) if p.isdigit() else p for p in str(version).strip().lower().split("."))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def read_json(path: Path, what: str) -> Any:
    if not path.is_file():
        raise CheckError(f"{what}: {path} does not exist")
    if path.stat().st_size == 0:
        raise CheckError(f"{what}: {path} is empty")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise CheckError(f"{what}: {path} is not valid JSON ({exc})") from exc


def _write(path: Optional[Path], doc: Dict[str, Any]) -> None:
    if path:
        path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _summary(lines: Iterable[str], path: Optional[Path]) -> None:
    text = "\n".join(lines) + "\n"
    print(text)
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)


# ── sbom ──────────────────────────────────────────────────────────────────────

def _locations(component: Dict[str, Any]) -> List[str]:
    return [str(p.get("value")) for p in component.get("properties") or []
            if _LOCATION_KEY.match(str(p.get("name")))]


def parse_dpkg(text: str) -> set:
    """`dpkg-query -W -f '${db:Status-Abbrev}\\t${Package}\\t${Version}\\n'` -> installed {(name, version)}."""
    out = set()
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[0].strip() == "ii":
            out.add((parts[1].strip(), parts[2].strip()))
    return out


def analyse_sbom(cdx: Dict[str, Any], pip_list: List[Dict[str, Any]],
                 min_components: int = MANIFEST_COMPONENTS,
                 dpkg: Optional[set] = None) -> Dict[str, Any]:
    """Return the facts and the list of failures for a CycloneDX image SBOM."""
    if cdx.get("bomFormat") != "CycloneDX":
        raise CheckError("SBOM is not a CycloneDX document (bomFormat missing)")
    components = cdx.get("components")
    if not isinstance(components, list):
        raise CheckError("SBOM has no 'components' list")
    if not isinstance(pip_list, list) or not pip_list:
        raise CheckError("pip list from the image is empty or not a list")

    by_type: Dict[str, int] = collections.Counter()
    os_pkgs: List[Dict[str, Any]] = []
    py_top: Dict[Tuple[str, str], List[str]] = {}
    py_other: List[Dict[str, Any]] = []
    py_all_names = set()
    os_release = None
    with_hashes = 0
    without_version = 0
    files = 0
    packages = 0
    for c in components:
        purl = str(c.get("purl") or "")
        kind = purl.split("/", 1)[0] if purl.startswith("pkg:") else f"(no purl: {c.get('type')})"
        by_type[kind] += 1
        if c.get("type") == "operating-system":
            os_release = f"{c.get('name')} {c.get('version')}".strip()
            continue
        if c.get("type") == "file":
            # Syft lists the files its packages own, each with digests. They are
            # evidence, not packages, and must not inflate the package count.
            files += 1
            continue
        packages += 1
        if c.get("hashes"):
            with_hashes += 1
        if not str(c.get("version") or "").strip():
            without_version += 1
        if purl.startswith(("pkg:deb/", "pkg:apk/", "pkg:rpm/")):
            os_pkgs.append(c)
        elif purl.startswith("pkg:pypi/"):
            name, version, locs = norm(c.get("name", "")), norm_version(c.get("version") or ""), _locations(c)
            py_all_names.add(name)
            if not locs or any(_TOP_LEVEL.search(p) for p in locs):
                py_top.setdefault((name, version), []).extend(locs)
            else:
                py_other.append({"name": c.get("name"), "version": version, "locations": locs})

    pip = {(norm(p["name"]), norm_version(p["version"])) for p in pip_list}
    sbom = set(py_top)
    missing = sorted(pip - sbom)            # installed, but the SBOM does not say so
    extra = sorted(sbom - pip)              # in the SBOM where pip looks, but pip does not list it

    forbidden = {norm(n): n for n in FORBIDDEN}
    forbidden_hits = sorted(
        {f"{forbidden[n]} (image SBOM)" for n in py_all_names if n in forbidden}
        | {f"{forbidden[norm(p['name'])]} (pip list)" for p in pip_list if norm(p["name"]) in forbidden})

    failures: List[str] = []
    if packages <= min_components:
        failures.append(f"SBOM has {packages} package components; an image SBOM must exceed the "
                        f"manifest-level SBOM's {min_components}")
    if not os_pkgs:
        failures.append("SBOM contains no operating-system packages (no pkg:deb/apk/rpm component)")
    if os_release is None:
        failures.append("SBOM does not identify the operating system (no operating-system component)")
    if not py_top:
        failures.append("SBOM contains no Python distributions")
    if missing:
        failures.append("installed in the image but absent from the SBOM: "
                        + ", ".join(f"{n}=={v}" for n, v in missing))
    if extra:
        failures.append("in the SBOM under site-packages but not in pip list: "
                        + ", ".join(f"{n}=={v}" for n, v in extra))
    if forbidden_hits:
        failures.append("removed packages are present: " + ", ".join(forbidden_hits))
    dpkg_result = None
    if dpkg is not None:
        if not dpkg:
            raise CheckError("dpkg-query output from the image lists no installed package")
        sbom_debs = {(str(c.get("name")), str(c.get("version"))) for c in os_pkgs
                     if str(c.get("purl")).startswith("pkg:deb/")}
        deb_missing, deb_extra = sorted(dpkg - sbom_debs), sorted(sbom_debs - dpkg)
        dpkg_result = {"dpkg_installed": len(dpkg), "sbom_deb_packages": len(sbom_debs),
                       "missing_from_sbom": [f"{n} {v}" for n, v in deb_missing],
                       "extra_in_sbom": [f"{n} {v}" for n, v in deb_extra]}
        if deb_missing:
            failures.append("installed per dpkg but absent from the SBOM: "
                            + ", ".join(f"{n} {v}" for n, v in deb_missing[:20])
                            + (f" (+{len(deb_missing) - 20} more)" if len(deb_missing) > 20 else ""))
        if deb_extra:
            failures.append("deb packages in the SBOM that dpkg does not list as installed: "
                            + ", ".join(f"{n} {v}" for n, v in deb_extra[:20])
                            + (f" (+{len(deb_extra) - 20} more)" if len(deb_extra) > 20 else ""))

    return {
        "components_total": len(components),
        "package_components": packages,
        "file_components": files,
        "components_by_purl_type": dict(sorted(by_type.items())),
        "os_release": os_release,
        "os_packages": len(os_pkgs),
        "python_distributions_pip_visible": len(py_top),
        "python_components_outside_pip_view": py_other,
        "pip_list_entries": len(pip),
        "dpkg_vs_sbom": dpkg_result,
        "pip_vs_sbom": {"missing_from_sbom": [f"{n}=={v}" for n, v in missing],
                        "extra_in_sbom": [f"{n}=={v}" for n, v in extra]},
        "package_components_with_hashes": with_hashes,
        "package_components_without_version": without_version,
        "forbidden_checked": list(FORBIDDEN),
        "forbidden_present": forbidden_hits,
        "min_components_exclusive": min_components,
        "serial_number": cdx.get("serialNumber"),
        "spec_version": cdx.get("specVersion"),
        "failures": failures,
    }


def cmd_sbom(args: argparse.Namespace) -> int:
    cdx = read_json(args.cdx, "CycloneDX SBOM")
    pip_list = read_json(args.pip_list, "pip list")
    dpkg = None
    if args.dpkg:
        if not args.dpkg.is_file():
            raise CheckError(f"dpkg list: {args.dpkg} does not exist")
        dpkg = parse_dpkg(args.dpkg.read_text(encoding="utf-8"))
    result = analyse_sbom(cdx, pip_list, args.min_components, dpkg)
    result["sbom_file"] = args.cdx.name
    result["sbom_sha256"] = sha256_file(args.cdx)
    if args.spdx:
        spdx = read_json(args.spdx, "SPDX SBOM")
        packages = spdx.get("packages")
        if not isinstance(packages, list) or not packages:
            raise CheckError("SPDX SBOM has no packages")
        result["spdx_packages"] = len(packages)
        result["spdx_version"] = spdx.get("spdxVersion")
    result["status"] = "FAIL" if result["failures"] else "PASS"
    _write(args.out, result)

    lines = ["### Image SBOM checks", "",
             "| check | value |", "|---|---|",
             f"| result | **{result['status']}** |",
             f"| package components (CycloneDX {result['spec_version']}) | {result['package_components']} "
             f"(must exceed {args.min_components}) |",
             f"| file components (files owned by packages, with digests) | {result['file_components']} |",
             f"| operating system | {result['os_release']} |",
             f"| operating-system packages | {result['os_packages']} |",
             f"| Python distributions (where pip looks) | {result['python_distributions_pip_visible']} |",
             f"| `pip list` entries in the image | {result['pip_list_entries']} |",
             f"| installed per `dpkg-query` in the image | "
             f"{(result['dpkg_vs_sbom'] or {}).get('dpkg_installed', 'NOT EXECUTED')} |",
             f"| Python components outside pip's view (vendored copies) | "
             f"{len(result['python_components_outside_pip_view'])} |",
             f"| package components carrying a hash | {result['package_components_with_hashes']} |",
             f"| package components without a version | {result['package_components_without_version']} |",
             f"| removed packages present ({', '.join(FORBIDDEN)}) | "
             f"{', '.join(result['forbidden_present']) or 'none'} |",
             f"| by purl type | {', '.join(f'{k} {v}' for k, v in result['components_by_purl_type'].items())} |"]
    if "spdx_packages" in result:
        lines.append(f"| SPDX packages ({result['spdx_version']}) | {result['spdx_packages']} |")
    for f in result["failures"]:
        lines.append("")
        lines.append(f"- FAIL: {f}")
        print(f"::error::image SBOM check: {f}", file=sys.stderr)
    _summary(lines, args.summary)
    return 1 if result["failures"] else 0


# ── gate ──────────────────────────────────────────────────────────────────────

def _finding(match: Dict[str, Any]) -> Dict[str, Any]:
    vuln = match.get("vulnerability") or {}
    art = match.get("artifact") or {}
    fix = vuln.get("fix") or {}
    return {
        "id": str(vuln.get("id") or ""),
        "aliases": sorted({str(r.get("id")) for r in match.get("relatedVulnerabilities") or [] if r.get("id")}
                          - {str(vuln.get("id") or "")}),
        "severity": str(vuln.get("severity") or "Unknown").capitalize(),
        "package": str(art.get("name") or ""),
        "version": str(art.get("version") or ""),
        "type": str(art.get("type") or ""),
        "purl": str(art.get("purl") or ""),
        "fix_state": str(fix.get("state") or "unknown"),
        "fix_versions": [str(v) for v in fix.get("versions") or []],
        "namespace": str(vuln.get("namespace") or ""),
        "data_source": str(vuln.get("dataSource") or ""),
    }


def evaluate_gate(report: Dict[str, Any], exceptions: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Classify Grype matches. Raises CheckError when the report is not a real scan."""
    matches = report.get("matches")
    if not isinstance(matches, list):
        raise CheckError("vulnerability report has no 'matches' list: the scan did not complete")
    if report.get("ignoredMatches"):
        # This workflow passes no ignore rule. A non-empty list means a scanner
        # configuration file was picked up from somewhere and hid findings.
        raise CheckError(f"scanner report carries {len(report['ignoredMatches'])} ignored match(es); "
                         "this gate accepts exceptions only through .github/security-exceptions.json")
    descriptor = report.get("descriptor") or {}
    if not descriptor.get("version"):
        raise CheckError("vulnerability report does not name the scanner version")
    distro = report.get("distro") or {}
    if not str(distro.get("name") or "").strip():
        # Without a distribution Grype cannot match operating-system packages,
        # and would report none: that is a scan that did not happen, not a pass.
        raise CheckError("scanner did not recognise the operating system from the SBOM; "
                         "operating-system packages were NOT matched")

    seen = set()
    findings: List[Dict[str, Any]] = []
    for n, m in enumerate(matches):
        if not isinstance(m, dict):
            raise CheckError(f"vulnerability report match {n} is not an object")
        f = _finding(m)
        if not f["id"] or not f["package"]:
            # It would be counted as "Unknown" and so never gate anything.
            raise CheckError(f"vulnerability report match {n} names no advisory or no package")
        if not (m.get("vulnerability") or {}).get("severity"):
            # "Unknown" stated by the scanner is a result; no severity at all is not.
            raise CheckError(f"vulnerability report match {n} ({f['id']}) carries no severity")
        # Namespace, severity and fix state are part of the key: a second feed's
        # "fixed High" must not disappear behind an earlier unfixed entry.
        key = (f["id"], f["package"], f["version"], f["type"], f["namespace"], f["severity"], f["fix_state"])
        if key in seen:
            continue
        seen.add(key)
        findings.append(f)

    counts = {s: 0 for s in SEVERITY_ORDER}
    fixable = {s: 0 for s in SEVERITY_ORDER}
    for f in findings:
        sev = f["severity"] if f["severity"] in counts else "Unknown"
        counts[sev] += 1
        if f["fix_state"] == "fixed":
            fixable[sev] += 1

    by_exception = {(str(e["id"]), norm(e["package"])): e for e in exceptions}
    used = set()
    blocking, excepted, high_critical = [], [], []
    for f in findings:
        if f["severity"] not in GATED_SEVERITIES:
            continue
        high_critical.append(f)
        if f["fix_state"] != "fixed":
            continue
        hit = None
        if f["type"] == "python":           # the register's entries are Python advisories
            for vid in [f["id"]] + f["aliases"]:
                hit = by_exception.get((vid, norm(f["package"])))
                if hit:
                    break
        if hit:
            used.add(hit["id"])
            excepted.append(dict(f, exception_id=hit["id"], exception_expires=hit["expires"]))
        else:
            blocking.append(f)

    order = {s: n for n, s in enumerate(SEVERITY_ORDER)}
    for group in (blocking, excepted, high_critical):
        group.sort(key=lambda f: (order.get(f["severity"], 9), f["package"], f["id"]))
    db = descriptor.get("db") or {}
    return {
        "scanner": {"name": descriptor.get("name"), "version": descriptor.get("version"), "db": db},
        "distro": {"name": distro.get("name"), "version": distro.get("version")},
        "matches_raw": len(matches),
        "findings": len(findings),
        "counts_by_severity": counts,
        "fix_available_by_severity": fixable,
        "gate_rule": "fail on High or Critical with a fixed version, unless a valid pip_audit entry in "
                     ".github/security-exceptions.json names the same advisory and Python package",
        "blocking": blocking,
        "excepted": excepted,
        "high_critical_all": high_critical,
        "exceptions_valid": len(exceptions),
        "exceptions_unused": sorted(str(e["id"]) for e in exceptions if e["id"] not in used),
        "status": "FAIL" if blocking else "PASS",
    }


def cmd_gate(args: argparse.Namespace) -> int:
    report = read_json(args.report, "vulnerability report")
    today = args.today or dt.datetime.now(dt.timezone.utc).date()
    try:
        exceptions = [e for e in scanner_exceptions.load(args.exceptions, today)
                      if not scanner_exceptions.unapproved([e], today, "pip_audit")]
    except scanner_exceptions.ExceptionFileError as exc:
        raise CheckError(f"invalid scanner exceptions file\n{exc}") from exc
    result = evaluate_gate(report, exceptions)
    if args.cross_check:
        # The same Grype over Syft's native SBOM of the same image. The native
        # format keeps details (Debian source packages) that CycloneDX may not;
        # anything it blocks that the CycloneDX scan missed blocks here too.
        other = evaluate_gate(read_json(args.cross_check, "cross-check report"), exceptions)
        key = lambda f: (f["id"], f["package"], f["version"], f["type"])   # noqa: E731
        mine = {key(f) for f in result["high_critical_all"]}
        theirs = {key(f) for f in other["high_critical_all"]}
        only_other_blocking = [f for f in other["blocking"] if key(f) not in {key(b) for b in result["blocking"]}]
        result["cross_check"] = {
            "report_file": args.cross_check.name,
            "report_sha256": sha256_file(args.cross_check),
            "counts_by_severity": other["counts_by_severity"],
            "fix_available_by_severity": other["fix_available_by_severity"],
            "high_critical_only_in_cyclonedx_scan": sorted(" ".join(k) for k in mine - theirs),
            "high_critical_only_in_cross_check": sorted(" ".join(k) for k in theirs - mine),
            "blocking_only_in_cross_check": only_other_blocking,
            "agrees_on_high_critical": mine == theirs,
        }
        result["blocking"] = result["blocking"] + only_other_blocking
        if result["blocking"]:
            result["status"] = "FAIL"
    if args.expect_scanner_version and result["scanner"]["version"] != args.expect_scanner_version:
        raise CheckError(f"report was written by scanner {result['scanner']['version']}, "
                         f"expected {args.expect_scanner_version}")
    result["report_file"] = args.report.name
    result["report_sha256"] = sha256_file(args.report)
    if args.sbom:
        # The link between the scan and the SBOM it was run over.
        result["sbom_file"] = args.sbom.name
        result["sbom_sha256"] = sha256_file(args.sbom)
        result["sbom_serial_number"] = read_json(args.sbom, "CycloneDX SBOM").get("serialNumber")
    _write(args.out, result)

    c, fx = result["counts_by_severity"], result["fix_available_by_severity"]
    lines = ["### Vulnerability scan of the image SBOM", "",
             f"Scanner {result['scanner']['name']} {result['scanner']['version']}, "
             f"distribution {result['distro']['name']} {result['distro']['version']}. "
             f"Gate: **{result['status']}** ({len(result['blocking'])} blocking, "
             f"{len(result['excepted'])} covered by a register entry).", "",
             "| severity | findings | with a fixed version |", "|---|---|---|"]
    lines += [f"| {s} | {c[s]} | {fx[s]} |" for s in SEVERITY_ORDER]
    if "cross_check" in result:
        cc = result["cross_check"]
        lines += ["", f"Cross-check (same scanner over Syft's native SBOM): High/Critical findings "
                      f"{'agree' if cc['agrees_on_high_critical'] else 'DIFFER'} "
                      f"({len(cc['high_critical_only_in_cross_check'])} only in the cross-check, "
                      f"{len(cc['high_critical_only_in_cyclonedx_scan'])} only in the CycloneDX scan)."]
    if result["high_critical_all"]:
        lines += ["", "| severity | package | installed | type | advisory | fix | gate |",
                  "|---|---|---|---|---|---|---|"]
        blocking_keys = {(f["id"], f["package"], f["version"]) for f in result["blocking"]}
        excepted_keys = {(f["id"], f["package"], f["version"]) for f in result["excepted"]}
        for f in result["high_critical_all"][:args.max_rows]:
            key = (f["id"], f["package"], f["version"])
            verdict = ("BLOCKING" if key in blocking_keys else
                       "excepted" if key in excepted_keys else "no fix available - reported")
            fix = ", ".join(f["fix_versions"]) or f["fix_state"]
            lines.append(f"| {f['severity']} | {f['package']} | {f['version']} | {f['type']} | "
                         f"{f['id']} | {fix} | {verdict} |")
        if len(result["high_critical_all"]) > args.max_rows:
            lines.append(f"\n{len(result['high_critical_all']) - args.max_rows} more High/Critical "
                         f"rows are in the uploaded gate report.")
    _summary(lines, args.summary)
    for f in result["blocking"]:
        print(f"::error::{f['severity']} {f['id']} in {f['package']} {f['version']} ({f['type']}); "
              f"fixed in {', '.join(f['fix_versions']) or 'a later version'}", file=sys.stderr)
    return 1 if result["blocking"] else 0


# ── provenance ────────────────────────────────────────────────────────────────

def base_image_materials(metadata: Dict[str, Any]) -> List[Dict[str, str]]:
    """Image materials BuildKit resolved for this build, with their sha256."""
    prov = metadata.get("buildx.build.provenance") or {}
    out = []
    # SLSA v0.2 names them `materials`; SLSA v1 `buildDefinition.resolvedDependencies`.
    listed = prov.get("materials") or (prov.get("buildDefinition") or {}).get("resolvedDependencies") or []
    for m in listed:
        uri, digest = str(m.get("uri") or ""), (m.get("digest") or {}).get("sha256")
        if uri.startswith("pkg:docker/") and digest:
            out.append({"uri": uri, "sha256": str(digest)})
    return out


def cmd_provenance(args: argparse.Namespace) -> int:
    metadata = read_json(args.metadata, "buildx metadata file")
    inspect = read_json(args.inspect, "docker image inspect output")
    if not isinstance(inspect, list) or len(inspect) != 1:
        raise CheckError("docker image inspect did not return exactly one image")
    image = inspect[0]
    image_id = str(image.get("Id") or "")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise CheckError(f"image ID is not a sha256 digest: {image_id!r}")
    materials = base_image_materials(metadata)
    base = [m for m in materials if "/python@" in m["uri"] or m["uri"].startswith("pkg:docker/python@")]
    if not base:
        raise CheckError("BuildKit provenance lists no base image material with a digest; "
                         "the base image this build used cannot be stated")
    env = os.environ
    args_in = dict(a.split("=", 1) for a in args.build_arg)
    doc = {
        "_notice": "UNSIGNED build record written by the job that built the image. It is not a "
                   "SLSA attestation and nothing here is cryptographically verifiable. The image "
                   "was built on a CI runner, loaded into the local Docker engine and never pushed.",
        "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": {
            "repository": env.get("GITHUB_REPOSITORY"),
            "commit": args.commit,
            "ref": env.get("GITHUB_REF"),
            "event": env.get("GITHUB_EVENT_NAME"),
        },
        "workflow": {
            "name": env.get("GITHUB_WORKFLOW"),
            "ref": env.get("GITHUB_WORKFLOW_REF"),
            "sha": env.get("GITHUB_WORKFLOW_SHA"),
            "job": env.get("GITHUB_JOB"),
            "run_id": env.get("GITHUB_RUN_ID"),
            "run_attempt": env.get("GITHUB_RUN_ATTEMPT"),
            "run_url": f"{env.get('GITHUB_SERVER_URL')}/{env.get('GITHUB_REPOSITORY')}"
                       f"/actions/runs/{env.get('GITHUB_RUN_ID')}",
            "actor": env.get("GITHUB_ACTOR"),
        },
        "builder": {
            "kind": "GitHub-hosted runner" if env.get("RUNNER_ENVIRONMENT") == "github-hosted"
                    else env.get("RUNNER_ENVIRONMENT"),
            "runner_name": env.get("RUNNER_NAME"),
            "runner_os": env.get("RUNNER_OS"),
            "runner_arch": env.get("RUNNER_ARCH"),
            "runner_image": env.get("ImageOS"),
            "runner_image_version": env.get("ImageVersion"),
            "docker": args.docker_version,
            "buildx": args.buildx_version,
        },
        "build": {
            "dockerfile": args.dockerfile.as_posix(),
            "dockerfile_sha256": sha256_file(args.dockerfile),
            "context": ".",
            "inputs_sha256": {p.as_posix(): sha256_file(p) for p in args.input if p.is_file()},
            "build_args": args_in,
            "secrets_used": "none by construction: the workflow passes no --secret and reads no secret",
            "platform": f"{image.get('Os')}/{image.get('Architecture')}",
        },
        "image": {
            "local_tag": args.tag,
            "image_id": image_id,
            "buildx_containerimage_digest": metadata.get("containerimage.digest"),
            "config_digest": args.config_digest or metadata.get("containerimage.config.digest"),
            "descriptor": metadata.get("containerimage.descriptor"),
            "repo_digests": image.get("RepoDigests") or [],
            "size_bytes": image.get("Size"),
            "created": image.get("Created"),
            "revision_label": (image.get("Config", {}).get("Labels") or {})
                              .get("org.opencontainers.image.revision"),
            "pushed": "no, by construction: the workflow has no registry login and no push step",
        },
        "base_image": {
            "reference": args.base_ref,
            "resolved_by_build": base,
            "registry_index_digest_before_build": args.base_index_digest or None,
            "all_image_materials": materials,
        },
        "tools": dict(t.split("=", 1) for t in args.tool),
        "signing": {
            "signed": False,
            "attestation": args.attestation,
        },
        "buildkit_provenance": metadata.get("buildx.build.provenance"),
    }
    if doc["image"]["revision_label"] != args.commit:
        raise CheckError(f"image revision label {doc['image']['revision_label']!r} is not the "
                         f"source commit {args.commit}")
    _write(args.out, doc)
    b = base[0]
    _summary(["### Build record (unsigned)", "",
              "| field | value |", "|---|---|",
              f"| source commit | `{args.commit}` |",
              f"| image ID | `{image_id}` |",
              f"| image config digest | `{doc['image']['config_digest']}` |",
              f"| buildx containerimage.digest | `{metadata.get('containerimage.digest')}` |",
              f"| base image | `{args.base_ref}` resolved to `sha256:{b['sha256']}` |",
              f"| Dockerfile sha256 | `{doc['build']['dockerfile_sha256']}` |",
              f"| build args | {', '.join(f'{k}={v}' for k, v in args_in.items())} |",
              f"| pushed to a registry | no |",
              f"| signed / attested | no - {args.attestation} |"], args.summary)
    return 0


# ── cli ───────────────────────────────────────────────────────────────────────

def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="command", required=True)

    s = sub.add_parser("sbom")
    s.add_argument("--cdx", type=Path, required=True)
    s.add_argument("--spdx", type=Path)
    s.add_argument("--pip-list", type=Path, required=True)
    s.add_argument("--dpkg", type=Path)
    s.add_argument("--min-components", type=int, default=MANIFEST_COMPONENTS)
    s.add_argument("--out", type=Path)
    s.add_argument("--summary", type=Path)
    s.set_defaults(fn=cmd_sbom)

    g = sub.add_parser("gate")
    g.add_argument("--report", type=Path, required=True)
    g.add_argument("--sbom", type=Path)
    g.add_argument("--cross-check", type=Path)
    g.add_argument("--exceptions", type=Path, default=scanner_exceptions.DEFAULT_FILE)
    g.add_argument("--today", type=dt.date.fromisoformat)
    g.add_argument("--expect-scanner-version")
    g.add_argument("--max-rows", type=int, default=60)
    g.add_argument("--out", type=Path)
    g.add_argument("--summary", type=Path)
    g.set_defaults(fn=cmd_gate)

    p = sub.add_parser("provenance")
    p.add_argument("--metadata", type=Path, required=True)
    p.add_argument("--inspect", type=Path, required=True)
    p.add_argument("--commit", required=True)
    p.add_argument("--tag", required=True)
    p.add_argument("--dockerfile", type=Path, default=Path("Dockerfile"))
    p.add_argument("--input", type=Path, action="append", default=[])
    p.add_argument("--build-arg", action="append", default=[])
    p.add_argument("--tool", action="append", default=[])
    p.add_argument("--base-ref", required=True)
    p.add_argument("--base-index-digest", default="")
    p.add_argument("--config-digest", default="")
    p.add_argument("--docker-version", default="")
    p.add_argument("--buildx-version", default="")
    p.add_argument("--attestation", required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--summary", type=Path)
    p.set_defaults(fn=cmd_provenance)

    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except CheckError as exc:
        print(f"::error::NOT EXECUTED - {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
