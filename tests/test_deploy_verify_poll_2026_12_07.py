"""Production release verification polls and needs a healthy reply from the candidate.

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
    """Run the verify step; `replies` are /health (status, body), the last repeating."""
    bash = shutil.which("bash")
    if bash is None or os.name == "nt":
        pytest.skip("needs a POSIX bash")
    for number, (status, body) in enumerate(replies, start=1):
        (tmp_path / f"reply{number}").write_text(body, encoding="utf-8")
        (tmp_path / f"status{number}").write_text(str(status), encoding="utf-8")
    (tmp_path / "count").write_text("0", encoding="utf-8")
    stubs = f"""
curl() {{
  n=$(( $(cat count) + 1 )); echo "$n" > count
  [ "$n" -le {len(replies)} ] || n={len(replies)}
  cp "reply$n" health.json        # the step calls: -o health.json -w '%{{http_code}}'
  cat "status$n"
}}
sleep() {{ :; }}
"""
    script = stubs + _step("deploy-prod", "Verify the running build")["run"]
    result = subprocess.run(
        [bash, "-c", script], cwd=tmp_path, capture_output=True, text=True, timeout=60,
        env={**os.environ, "RELEASE_SHA": SHA, "PROD_HOSTNAME": "prod.invalid"})
    return result, int((tmp_path / "count").read_text())


def _health(sha, status=200):
    return status, '{"git_sha": "%s"}' % sha


def test_a_candidate_that_appears_late_is_accepted(tmp_path):
    result, reads = _run_verify(
        tmp_path, [_health(OLD), (200, "<html>"), ("000", ""), _health(SHA, 503), _health(SHA)])
    assert result.returncode == 0, result.stdout + result.stderr
    assert reads == 5


@pytest.mark.parametrize("reply", [
    _health(OLD), _health(""), (200, "{}"), (200, "<html>"), _health(SHA[:12]),
    _health(SHA, 503), _health(SHA, 500),
])
def test_anything_but_a_healthy_candidate_still_fails_after_a_bounded_wait(tmp_path, reply):
    result, reads = _run_verify(tmp_path, [reply])
    assert result.returncode != 0
    assert reads == 20


def test_a_production_request_with_migrations_stops_dev_before_any_step():
    first = _steps("deploy-dev")[0]
    assert first["if"] == "inputs.environment == 'production' && inputs.run_migrations != 'false'"
    assert "exit 1" in first["run"]


def test_a_manifest_failure_still_reaches_the_rollback_step():
    names = [s.get("name", "") for s in _steps("deploy-prod")]
    rollback = names.index("Roll back PROD if the release did not come up")
    for name in ("Write the release manifest", "Upload the release manifest"):
        assert names.index(name) < rollback
    assert not [s for s in _steps("deploy-prod") if s.get("continue-on-error")]
    # The whole condition: any added clause could keep a record failure from rolling back.
    assert _step("deploy-prod", "Roll back PROD")["if"] == (
        "failure() && steps.capture.outputs.previous_image != ''")
