"""Production release verification polls, and only a failed check rolls back.

Findings from the review of backend PR #285. The workflow is read as data; the
verification script is also run, with `curl` and `sleep` replaced by shell
functions, so no network and no waiting.
"""
import os
import shutil
import subprocess

import pytest
import yaml

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEPLOY = os.path.join(REPO, ".github", "workflows", "deploy-backend.yml")
SHA = "a" * 40
OLD = "b" * 40


def _steps(job):
    with open(DEPLOY, encoding="utf-8") as fh:
        return yaml.safe_load(fh)["jobs"][job]["steps"]


def _step(job, name):
    return next(s for s in _steps(job) if s.get("name", "").startswith(name))


def _run_verify(tmp_path, replies):
    """Run the verify step; `replies` are /health bodies, the last one repeating."""
    bash = shutil.which("bash")
    if bash is None or os.name == "nt":
        pytest.skip("needs a POSIX bash")
    for number, body in enumerate(replies, start=1):
        (tmp_path / f"reply{number}").write_text(body, encoding="utf-8")
    (tmp_path / "count").write_text("0", encoding="utf-8")
    stubs = f"""
curl() {{
  n=$(( $(cat count) + 1 )); echo "$n" > count
  [ "$n" -le {len(replies)} ] || n={len(replies)}
  cat "reply$n"
}}
sleep() {{ :; }}
"""
    script = stubs + _step("deploy-prod", "Verify the running build")["run"]
    result = subprocess.run(
        [bash, "-c", script], cwd=tmp_path, capture_output=True, text=True, timeout=60,
        env={**os.environ, "RELEASE_SHA": SHA, "PROD_HOSTNAME": "prod.invalid"})
    return result, int((tmp_path / "count").read_text())


def _health(sha):
    return '{"git_sha": "%s"}' % sha


def test_a_candidate_that_appears_late_is_accepted(tmp_path):
    result, reads = _run_verify(tmp_path, [_health(OLD), "<html>", "", _health(SHA)])
    assert result.returncode == 0, result.stdout + result.stderr
    assert reads == 4


@pytest.mark.parametrize("body", [_health(OLD), _health(""), "{}", "<html>", _health(SHA[:12])])
def test_anything_but_the_candidate_still_fails_after_a_bounded_wait(tmp_path, body):
    result, reads = _run_verify(tmp_path, [body])
    assert result.returncode != 0
    assert reads == 20


def test_a_production_request_with_migrations_stops_dev_before_any_step():
    first = _steps("deploy-dev")[0]
    assert first["if"] == "inputs.environment == 'production' && inputs.run_migrations != 'false'"
    assert "exit 1" in first["run"]


def test_a_manifest_failure_fails_the_job_but_does_not_roll_back():
    names = [s.get("name", "") for s in _steps("deploy-prod")]
    rollback = names.index("Roll back PROD if the release did not come up")
    for name, step_id in (("Write the release manifest", "manifest"),
                          ("Upload the release manifest", "manifest_upload")):
        step = _step("deploy-prod", name)
        assert step["id"] == step_id and step["continue-on-error"] is True
        assert names.index(name) < rollback
    last = _steps("deploy-prod")[-1]
    assert names.index(last["name"]) > rollback
    assert "steps.manifest.outcome == 'failure'" in last["if"]
    assert "steps.manifest_upload.outcome == 'failure'" in last["if"]
    assert "exit 1" in last["run"]


def test_no_release_check_is_allowed_to_fail_silently():
    tolerated = [s["name"] for s in _steps("deploy-prod") if s.get("continue-on-error")]
    assert tolerated == ["Write the release manifest", "Upload the release manifest"]
