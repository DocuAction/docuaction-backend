"""scripts/ci/image_sbom_check.py: the pass/fail decisions of the Image SBOM workflow.

Pure tests: no Docker, no network, no scanner. Synthetic CycloneDX and Grype
documents pin that an empty or OS-less SBOM fails, that a disagreement with
`pip list` fails in either direction, that the removed packages fail, and that
the vulnerability gate fails on High/Critical with a fix unless the existing
register covers that exact advisory and Python package.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest

from scripts.ci import image_sbom_check as chk

REPO = Path(__file__).resolve().parents[1]
TODAY = dt.date(2026, 12, 6)
SITE = "/usr/local/lib/python3.12/site-packages"


def _py(name, version, path=None):
    path = path or f"{SITE}/{name}-{version}.dist-info/METADATA"
    return {"type": "library", "name": name, "version": version, "purl": f"pkg:pypi/{name}@{version}",
            "properties": [{"name": "syft:location:0:path", "value": path}]}


def _deb(n):
    return {"type": "library", "name": f"lib{n}", "version": "1.0-1",
            "purl": f"pkg:deb/debian/lib{n}@1.0-1?distro=debian-13"}


def _cdx(py, debs=45, with_os=True):
    comps = [_deb(n) for n in range(debs)] + list(py)
    if with_os:
        comps.append({"type": "operating-system", "name": "debian", "version": "13"})
    return {"bomFormat": "CycloneDX", "specVersion": "1.6", "serialNumber": "urn:uuid:test", "components": comps}


PIP = [{"name": "fastapi", "version": "0.115.0"}, {"name": "PyJWT", "version": "2.15.1"},
       {"name": "typing_extensions", "version": "4.12.2"}]
PY = [_py("fastapi", "0.115.0"), _py("pyjwt", "2.15.1"), _py("typing-extensions", "4.12.2")]


def test_matching_sbom_passes_and_counts_os_and_python_separately():
    r = chk.analyse_sbom(_cdx(PY), PIP)
    assert r["failures"] == []
    assert (r["os_packages"], r["python_distributions_pip_visible"], r["components_total"]) == (45, 3, 49)
    assert r["os_release"] == "debian 13"


def test_file_components_do_not_count_towards_the_package_threshold():
    files = [{"type": "file", "name": f"/usr/lib/f{n}", "hashes": [{"alg": "SHA-256", "content": "00"}]}
             for n in range(500)]
    cdx = _cdx(PY, debs=36)
    cdx["components"] += files
    r = chk.analyse_sbom(cdx, PIP)
    assert (r["package_components"], r["file_components"], r["package_components_with_hashes"]) == (39, 500, 0)
    assert any("must exceed" in f for f in r["failures"])


def test_sbom_not_larger_than_the_manifest_sbom_fails():
    r = chk.analyse_sbom(_cdx(PY, debs=36), PIP)          # 36 + 3 + 1 = 40, not > 40
    assert any("must exceed" in f for f in r["failures"])


def test_sbom_without_os_packages_or_os_identity_fails():
    many = [_py(f"pkg{n}", "1") for n in range(50)]
    r = chk.analyse_sbom(_cdx(many, debs=0, with_os=False), [{"name": f"pkg{n}", "version": "1"} for n in range(50)])
    assert any("no operating-system packages" in f for f in r["failures"])
    assert any("does not identify the operating system" in f for f in r["failures"])


def test_installed_distribution_missing_from_sbom_fails():
    r = chk.analyse_sbom(_cdx(PY[:2]), PIP)
    assert r["pip_vs_sbom"]["missing_from_sbom"] == ["typing-extensions==4.12.2"]
    assert any("absent from the SBOM" in f for f in r["failures"])


def test_version_disagreement_fails_in_both_directions():
    r = chk.analyse_sbom(_cdx([PY[0], _py("pyjwt", "2.15.0"), PY[2]]), PIP)
    assert r["pip_vs_sbom"] == {"missing_from_sbom": ["pyjwt==2.15.1"], "extra_in_sbom": ["pyjwt==2.15.0"]}


def test_vendored_copy_is_reported_but_is_not_a_mismatch():
    vendored = _py("packaging", "24.2", f"{SITE}/setuptools/_vendor/packaging-24.2.dist-info/METADATA")
    r = chk.analyse_sbom(_cdx(PY + [vendored]), PIP)
    assert r["failures"] == []
    assert [c["name"] for c in r["python_components_outside_pip_view"]] == ["packaging"]


@pytest.mark.parametrize("name", list(chk.FORBIDDEN))
def test_removed_package_fails_from_either_source(name):
    in_sbom = chk.analyse_sbom(_cdx(PY + [_py(name, "1.0")]), PIP + [{"name": name, "version": "1.0"}])
    assert any("removed packages are present" in f for f in in_sbom["failures"])
    only_pip = chk.analyse_sbom(_cdx(PY), PIP + [{"name": name, "version": "1.0"}])
    assert any(f"{name} (pip list)" in h for h in only_pip["forbidden_present"])


def test_vendored_removed_package_still_fails():
    vendored = _py("rsa", "4.9", f"{SITE}/somepkg/_vendor/rsa-4.9.dist-info/METADATA")
    assert chk.analyse_sbom(_cdx(PY + [vendored]), PIP)["forbidden_present"] == ["rsa (image SBOM)"]


def test_pyasn1_modules_is_not_mistaken_for_pyasn1():
    r = chk.analyse_sbom(_cdx(PY + [_py("pyasn1-modules", "0.4.1")]), PIP + [{"name": "pyasn1_modules", "version": "0.4.1"}])
    assert r["forbidden_present"] == []


def test_not_a_cyclonedx_document_is_an_error_not_a_pass():
    with pytest.raises(chk.CheckError):
        chk.analyse_sbom({"components": []}, PIP)
    with pytest.raises(chk.CheckError):
        chk.analyse_sbom(_cdx(PY), [])


# ── gate ──────────────────────────────────────────────────────────────────────

def _match(vid, sev, name, version, typ="python", state="fixed", fixes=("9.9",), related=()):
    return {"vulnerability": {"id": vid, "severity": sev, "fix": {"state": state, "versions": list(fixes)}},
            "relatedVulnerabilities": [{"id": r} for r in related],
            "artifact": {"name": name, "version": version, "type": typ}}


def _report(matches, distro="debian"):
    return {"matches": matches, "descriptor": {"name": "grype", "version": "0.122.1", "db": {}},
            "distro": {"name": distro, "version": "13"}}


def _exc(**over):
    e = {"id": "GHSA-3qf3-8w2g-rqmx", "package": "Example_Pkg",
         "justification": "Reachable path is pinned to a single algorithm; fix tracked in a PR.",
         "owner": "owner-login", "approved_on": "2026-12-01", "expires": "2027-01-15"}
    e.update(over)
    return e


def test_gate_passes_with_no_findings():
    r = chk.evaluate_gate(_report([]), [])
    assert r["status"] == "PASS" and r["findings"] == 0


def test_high_and_critical_with_a_fix_block():
    r = chk.evaluate_gate(_report([_match("CVE-2026-0001", "High", "libx", "1", typ="deb"),
                                   _match("GHSA-aaaa-bbbb-cccc", "Critical", "pkg", "1")]), [])
    assert r["status"] == "FAIL"
    assert [f["severity"] for f in r["blocking"]] == ["Critical", "High"]


def test_high_without_a_fix_is_reported_but_does_not_block():
    r = chk.evaluate_gate(_report([_match("CVE-2026-0002", "High", "libx", "1", typ="deb", state="wont-fix", fixes=()),
                                   _match("CVE-2026-0003", "Critical", "liby", "1", typ="deb", state="not-fixed", fixes=())]), [])
    assert r["status"] == "PASS"
    assert len(r["high_critical_all"]) == 2 and r["blocking"] == []
    assert r["counts_by_severity"]["High"] == 1 and r["fix_available_by_severity"]["High"] == 0


def test_medium_with_a_fix_does_not_block_but_is_counted():
    r = chk.evaluate_gate(_report([_match("CVE-2026-0004", "Medium", "pkg", "1")]), [])
    assert r["status"] == "PASS" and r["fix_available_by_severity"]["Medium"] == 1


def test_duplicate_matches_are_counted_once():
    m = _match("CVE-2026-0005", "High", "pkg", "1")
    r = chk.evaluate_gate(_report([m, dict(m)]), [])
    assert r["matches_raw"] == 2 and r["findings"] == 1 and len(r["blocking"]) == 1


def test_register_entry_covers_the_same_advisory_and_python_package_only():
    hit = _match("GHSA-3qf3-8w2g-rqmx", "High", "example-pkg", "1")
    via_alias = _match("CVE-2026-0006", "High", "example.pkg", "2", related=("GHSA-3qf3-8w2g-rqmx",))
    other_pkg = _match("GHSA-3qf3-8w2g-rqmx", "High", "another", "1")
    os_pkg = _match("GHSA-3qf3-8w2g-rqmx", "High", "example-pkg", "1", typ="deb")
    r = chk.evaluate_gate(_report([hit, via_alias, other_pkg, os_pkg]), [_exc()])
    assert sorted((f["package"], f["type"]) for f in r["excepted"]) == [("example-pkg", "python"), ("example.pkg", "python")]
    assert sorted((f["package"], f["type"]) for f in r["blocking"]) == [("another", "python"), ("example-pkg", "deb")]
    assert r["status"] == "FAIL" and r["exceptions_unused"] == []


def test_unused_exception_is_reported():
    assert chk.evaluate_gate(_report([]), [_exc()])["exceptions_unused"] == ["GHSA-3qf3-8w2g-rqmx"]


def test_report_without_matches_or_distro_is_an_error_not_a_pass():
    with pytest.raises(chk.CheckError):
        chk.evaluate_gate({"descriptor": {"version": "0.122.1"}, "distro": {"name": "debian"}}, [])
    with pytest.raises(chk.CheckError):
        chk.evaluate_gate(_report([], distro=""), [])
    with pytest.raises(chk.CheckError):
        chk.evaluate_gate({"matches": [], "distro": {"name": "debian"}}, [])


# ── command line ──────────────────────────────────────────────────────────────

def _files(tmp_path, cdx, pip=PIP):
    c, p = tmp_path / "sbom.cdx.json", tmp_path / "pip.json"
    c.write_text(json.dumps(cdx), encoding="utf-8")
    p.write_text(json.dumps(pip), encoding="utf-8")
    return c, p


def test_cli_sbom_exit_codes(tmp_path):
    c, p = _files(tmp_path, _cdx(PY))
    out = tmp_path / "out.json"
    assert chk.main(["sbom", "--cdx", str(c), "--pip-list", str(p), "--out", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["status"] == "PASS"
    c, p = _files(tmp_path, _cdx(PY[:1]))
    assert chk.main(["sbom", "--cdx", str(c), "--pip-list", str(p)]) == 1
    assert chk.main(["sbom", "--cdx", str(tmp_path / "absent.json"), "--pip-list", str(p)]) == 2
    (tmp_path / "empty.json").write_text("", encoding="utf-8")
    assert chk.main(["sbom", "--cdx", str(tmp_path / "empty.json"), "--pip-list", str(p)]) == 2


def test_cli_gate_exit_codes_and_sbom_link(tmp_path):
    c, _ = _files(tmp_path, _cdx(PY))
    rep, out, reg = tmp_path / "grype.json", tmp_path / "gate.json", tmp_path / "ex.json"
    reg.write_text(json.dumps({"pip_audit": []}), encoding="utf-8")
    base = ["gate", "--report", str(rep), "--sbom", str(c), "--exceptions", str(reg),
            "--today", TODAY.isoformat(), "--out", str(out)]
    rep.write_text(json.dumps(_report([])), encoding="utf-8")
    assert chk.main(base + ["--expect-scanner-version", "0.122.1"]) == 0
    gate = json.loads(out.read_text(encoding="utf-8"))
    assert gate["sbom_sha256"] == chk.sha256_file(c) and gate["sbom_serial_number"] == "urn:uuid:test"
    assert chk.main(base + ["--expect-scanner-version", "0.1.0"]) == 2
    rep.write_text(json.dumps(_report([_match("CVE-2026-0007", "Critical", "pkg", "1")])), encoding="utf-8")
    assert chk.main(base) == 1
    # An expired register entry is an error for this gate too, never a silent ignore.
    reg.write_text(json.dumps({"pip_audit": [_exc(approved_on="2026-08-01", expires="2026-09-01")]}), encoding="utf-8")
    assert chk.main(base) == 2


def test_gate_reads_the_committed_register_without_error():
    assert chk.evaluate_gate(_report([]), chk.scanner_exceptions.load(
        REPO / ".github/security-exceptions.json", TODAY))["status"] == "PASS"


def test_base_image_materials_from_either_provenance_shape():
    v02 = {"buildx.build.provenance": {"materials": [
        {"uri": "pkg:docker/python@3.12-slim?platform=linux%2Famd64", "digest": {"sha256": "ab" * 32}},
        {"uri": "https://example.invalid/context", "digest": {"sha256": "cd" * 32}}]}}
    v1 = {"buildx.build.provenance": {"buildDefinition": {"resolvedDependencies": v02["buildx.build.provenance"]["materials"]}}}
    for doc in (v02, v1):
        assert chk.base_image_materials(doc) == [
            {"uri": "pkg:docker/python@3.12-slim?platform=linux%2Famd64", "sha256": "ab" * 32}]
    assert chk.base_image_materials({}) == []


def test_workflow_is_pinned_never_pushes_and_needs_no_secret():
    text = (REPO / ".github/workflows/image-sbom.yml").read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    for banned in ("docker push", "--push", "docker login", "az login", "azure/login", "az acr",
                   "secrets.", "|| true", "continue-on-error"):
        assert banned not in code, banned
    uses = [line.split("uses:", 1)[1].split("#")[0].strip() for line in code.splitlines() if "uses:" in line]
    assert uses and all(len(u.split("@", 1)[1]) == 40 for u in uses), uses
    assert "permissions: {}" in code and "retention-days: 90" in code


def test_no_scanner_configuration_file_in_the_repository():
    assert [p.name for p in REPO.iterdir() if p.name.startswith((".syft", ".grype"))] == []


def test_ignored_matches_in_the_report_are_an_error():
    rep = _report([])
    rep["ignoredMatches"] = [_match("CVE-2026-0008", "Critical", "pkg", "1")]
    with pytest.raises(chk.CheckError):
        chk.evaluate_gate(rep, [])


def test_dpkg_comparison_fails_in_both_directions():
    cdx = _cdx(PY)
    full = {(f"lib{n}", "1.0-1") for n in range(45)}
    assert chk.analyse_sbom(cdx, PIP, dpkg=full)["failures"] == []
    r = chk.analyse_sbom(cdx, PIP, dpkg=(full - {("lib0", "1.0-1")}) | {("ffmpeg", "7:7.1-3")})
    assert r["dpkg_vs_sbom"]["missing_from_sbom"] == ["ffmpeg 7:7.1-3"]
    assert r["dpkg_vs_sbom"]["extra_in_sbom"] == ["lib0 1.0-1"]
    assert len(r["failures"]) == 2
    with pytest.raises(chk.CheckError):
        chk.analyse_sbom(cdx, PIP, dpkg=set())


def test_parse_dpkg_keeps_installed_rows_only():
    text = "ii \tlibc6\t2.41-12\nrc \told\t1.0\nii \tffmpeg\t7:7.1-3\n"
    assert chk.parse_dpkg(text) == {("libc6", "2.41-12"), ("ffmpeg", "7:7.1-3")}


def test_version_spelling_differences_are_not_a_mismatch():
    r = chk.analyse_sbom(_cdx(PY + [_py("certifi", "2026.01.04")]), PIP + [{"name": "certifi", "version": "2026.1.4"}])
    assert r["failures"] == []


def test_cross_check_blocks_what_the_cyclonedx_scan_missed(tmp_path):
    c, _ = _files(tmp_path, _cdx(PY))
    rep, other, reg, out = (tmp_path / n for n in ("a.json", "b.json", "ex.json", "gate.json"))
    reg.write_text(json.dumps({"pip_audit": []}), encoding="utf-8")
    rep.write_text(json.dumps(_report([])), encoding="utf-8")
    other.write_text(json.dumps(_report([_match("CVE-2026-0009", "High", "libz", "1", typ="deb")])), encoding="utf-8")
    argv = ["gate", "--report", str(rep), "--sbom", str(c), "--cross-check", str(other),
            "--exceptions", str(reg), "--today", TODAY.isoformat(), "--out", str(out)]
    assert chk.main(argv) == 1
    gate = json.loads(out.read_text(encoding="utf-8"))
    assert gate["status"] == "FAIL" and gate["cross_check"]["agrees_on_high_critical"] is False
    other.write_text(json.dumps(_report([])), encoding="utf-8")
    assert chk.main(argv) == 0
