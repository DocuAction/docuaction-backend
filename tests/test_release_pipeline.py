"""The release pipeline's own safety properties, asserted as tests.

WHY THIS FILE EXISTS
────────────────────
The backend deployed a ZIP to Azure App Services that run CUSTOM CONTAINERS.
The Dockerfile runs gunicorn from /app inside the image, and DEV has
WEBSITES_ENABLE_APP_SERVICE_STORAGE=false, so the ZIP landed somewhere the
running container could not see. Nothing failed. The deployment would have
reported success while the app kept running the previous image - a silent
no-op recorded as a successful release.

That defect was invisible because nothing checked the SHAPE of the pipeline.
Everything here is a property that, had it been asserted, would have caught it
the day it was introduced:

  * the container deployment must never use zip deployment
  * the thing deployed must be an immutable digest, not a movable tag
  * the rollback point must be captured BEFORE the change, not after
  * migrations must run BEFORE the image change, because the new image expects
    the new schema
  * production must require its own authorisation
  * a candidate must reach a registry only after its smoke test passed

These are static assertions over the workflow files: they need no Azure, no
Docker and no network, so they run in the ordinary suite on any machine.
"""

from __future__ import annotations

import io
import os
import re

import pytest

try:
    import yaml
except ImportError:  # pragma: no cover - yaml is a project dependency
    yaml = None

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEPLOY = os.path.join(REPO, ".github", "workflows", "deploy-backend.yml")
CONTAINER = os.path.join(REPO, ".github", "workflows", "container-release.yml")
DEV_RELEASE = os.path.join(REPO, ".github", "workflows", "dev-release.yml")
MIGRATION_PREFLIGHT = os.path.join(REPO, ".github", "workflows", "migration-preflight.yml")
SECURITY_NIGHTLY = os.path.join(REPO, ".github", "workflows", "security-nightly.yml")

pytestmark = pytest.mark.skipif(yaml is None, reason="PyYAML unavailable")


def _text(path: str) -> str:
    return io.open(path, encoding="utf-8").read()


def _doc(path: str) -> dict:
    return yaml.safe_load(_text(path))


def _job(path: str, name: str) -> dict:
    return _doc(path)["jobs"][name]


def _steps_text(job: dict) -> str:
    """Everything a job actually runs, with comments stripped.

    Comments are removed deliberately: this file explains the zip defect in
    prose inside those very workflows, and a naive substring search would
    flag the explanation as the defect.
    """
    out = []
    for step in job.get("steps", []):
        run = step.get("run") or ""
        out.append("\n".join(
            line for line in run.splitlines() if not line.strip().startswith("#")))
    return "\n".join(out)


# ── the defect that started this ─────────────────────────────────────────────

@pytest.mark.parametrize("job", ["deploy-dev", "deploy-prod"])
def test_container_deployment_never_uses_zip_deployment(job):
    """A ZIP cannot reach a custom-container App Service. If this ever passes
    again the deployment silently stops working while reporting success."""
    body = _steps_text(_job(DEPLOY, job))
    assert "az webapp deploy" not in body, (
        f"{job} runs `az webapp deploy`. These are custom container apps: the "
        f"deployable unit is an image digest, and a zip deployment is a silent "
        f"no-op against them.")
    assert "--type zip" not in body


@pytest.mark.parametrize("job", ["deploy-dev", "deploy-prod"])
def test_deployment_sets_a_container_image(job):
    """Either supported mechanism counts; what matters is that the job changes
    the container image. DEV patches linuxFxVersion on /config/web directly,
    because the CLI form needs an appsettings read this identity must not have.
    PROD now patches /config/web the same way, via its own OIDC identity."""
    body = _steps_text(_job(DEPLOY, job))
    cli = "az webapp config container set" in body
    patch = "az rest --method PATCH" in body and "linuxFxVersion" in body
    assert cli or patch, f"{job} must deploy by setting the container image"


# ── immutability ─────────────────────────────────────────────────────────────

def test_dev_resolves_a_tag_to_an_immutable_digest_before_changing_anything():
    """A tag can be moved. What was validated and what ships must be the same
    bytes, so the tag is resolved to a digest and everything after uses that."""
    job = _job(DEPLOY, "deploy-dev")
    names = [s.get("name", "") for s in job["steps"]]
    body = _steps_text(job)
    assert "manifest show-metadata" in body and "digest" in body
    resolve = next(i for i, n in enumerate(names) if "exists in the DEV registry" in n)
    change = next(i for i, n in enumerate(names) if "candidate image by digest" in n)
    assert resolve < change, "the image must be resolved and verified before it is deployed"


def test_the_deployed_reference_is_a_digest_not_a_bare_tag():
    body = _steps_text(_job(DEPLOY, "deploy-dev"))
    setter = next(l for l in body.splitlines()
                  if "linuxFxVersion" in l and "steps.resolve.outputs.digest" in l)
    assert "@${{ steps.resolve.outputs.digest }}" in setter, (
        "DEV must be pointed at a digest, not a tag")


# ── ordering: the properties that make a failure survivable ──────────────────

def test_the_rollback_point_is_captured_before_the_image_changes():
    job = _job(DEPLOY, "deploy-dev")
    names = [s.get("name", "") for s in job["steps"]]
    capture = next(i for i, n in enumerate(names) if "rollback point" in n.lower())
    change = next(i for i, n in enumerate(names) if "candidate image by digest" in n)
    assert capture < change, (
        "the previous image must be recorded before it is replaced, or there is "
        "nothing to roll back to")


def test_migrations_run_before_the_image_change():
    """The new image expects the new schema. Reversing these two means the new
    code starts against the old schema."""
    job = _job(DEPLOY, "deploy-dev")
    names = [s.get("name", "") for s in job["steps"]]
    migrate = next(i for i, n in enumerate(names) if "run approved migrations" in n.lower())
    change = next(i for i, n in enumerate(names) if "candidate image by digest" in n)
    assert migrate < change


def test_migrations_are_gated_and_not_automatic():
    step = next(s for s in _job(DEPLOY, "deploy-dev")["steps"]
                if "run approved migrations" in s.get("name", "").lower())
    assert "run_migrations" in (step.get("if") or ""), (
        "schema change must be a deliberate, separately requested act")


def test_dev_has_a_rollback_step_that_does_not_rebuild_from_source():
    job = _job(DEPLOY, "deploy-dev")
    step = next(s for s in job["steps"] if "roll back" in s.get("name", "").lower())
    assert "failure()" in (step.get("if") or "")
    body = step["run"]
    assert "previous_image" in body
    assert "docker build" not in body and "az acr build" not in body, (
        "incident response must not depend on rebuilding source")


# ── authorisation boundaries ─────────────────────────────────────────────────

def test_production_requires_its_own_authorisation():
    """A dispatch selecting 'dev' must never be able to reach production."""
    cond = _job(DEPLOY, "deploy-prod")["if"]
    assert "== 'production'" in cond
    assert "'dev'" not in cond, "DEV-only authority must not deploy production"


def test_production_is_gated_behind_a_successful_dev_deployment():
    """deploy-prod needs the DEV deployment AND the fail-closed Production preflight."""
    assert set(_job(DEPLOY, "deploy-prod")["needs"]) == {"deploy-dev", "prod-preflight"}


def test_production_preflight_is_read_only_and_binds_an_immutable_candidate():
    """The preflight holds no cloud identity, no secrets and no database access; it
    refuses unless the request names a full commit SHA that is on main, whose image
    tag is a prefix, with DEV validation recorded and no migrations requested."""
    job = _job(DEPLOY, "prod-preflight")
    assert job["if"] == "inputs.environment == 'production'"
    assert job["permissions"] == {"contents": "read"}
    text = _text(DEPLOY)
    pre = text[text.index("  prod-preflight:"):text.index("  deploy-dev:")]
    for banned in ("azure/login", "secrets.", "az ", "psql", "alembic upgrade", "id-token"):
        assert banned not in pre, f"preflight must stay read-only ({banned!r})"
    for needle in ("refs/heads/main", "merge-base --is-ancestor", "dev_validation_ref is required",
                   "run_migrations must be 'false'", "candidate Alembic head", "expected_schema_head"):
        assert needle in pre, f"preflight must check: {needle}"
    inputs = _dispatch_inputs(DEPLOY)
    assert {"release_sha", "dev_validation_ref", "expected_schema_head"} <= inputs


def test_production_release_path_runs_no_seed_import_fixture_or_backfill():
    """Nothing in the Production job may migrate, seed, import, backfill or load fixtures
    (the one `az acr import` is the image digest promotion)."""
    text = _text(DEPLOY)
    prod = text[text.index("  deploy-prod:"):]
    lowered = prod.lower()
    for banned in ("alembic upgrade", "alembic stamp", "psql ", "seed", "backfill", "fixture",
                   "pg_restore", "pg_dump", "create_all", "run_migrations"):
        assert banned not in lowered, f"Production job must not contain {banned!r}"
    for needle in ("az acr import", "Capture the PROD rollback point BEFORE any change",
                   "Verify the running build is the candidate", "release-manifest.json",
                   "group: docuaction-prod-release", "cancel-in-progress: false"):
        assert needle in prod, f"Production job must contain: {needle}"


def test_both_deployments_are_bound_to_a_protected_environment():
    assert _job(DEPLOY, "deploy-dev")["environment"] == "development"
    assert _job(DEPLOY, "deploy-prod")["environment"] == "production"


def test_a_tag_push_builds_but_cannot_deploy():
    """Both deploy jobs gate on an input that is empty for a push event, so a
    tag push produces an artifact and stops. `inputs.environment` (not
    `github.event.inputs.environment`) is what makes this also work under a
    workflow_call from dev-release.yml, which has no `github.event.inputs` at
    all - the `inputs` context is what's shared between workflow_dispatch and
    workflow_call, and it is empty for a push event exactly like the old
    reference was."""
    for job in ("deploy-dev", "deploy-prod"):
        assert "inputs.environment" in _job(DEPLOY, job)["if"]


# ── promotion preserves identity ─────────────────────────────────────────────

def _promote_step(job: dict) -> dict:
    return next(s for s in job["steps"] if s.get("id") == "promote")


def test_prod_promotes_the_dev_validated_digest_rather_than_rebuilding():
    job = _job(DEPLOY, "deploy-prod")
    body = _steps_text(job)
    assert "az acr import" in body, (
        "production must receive the image DEV validated, not a fresh build")
    # zizmor template-injection fix (2026-10-18): needs.deploy-dev's output is
    # no longer spliced with ${{ }} into the run script; it's passed through
    # env: and read back as a shell variable. Check it at its new source of
    # truth instead of in the script text.
    assert _promote_step(job)["env"]["DEV_DEPLOYED_DIGEST"] == "${{ needs.deploy-dev.outputs.deployed_digest }}"
    assert "${DEV_DEPLOYED_DIGEST}" in body
    assert "docker build" not in body


def test_prod_import_authenticates_by_source_registry_resource_id():
    """PROD run 34312130203 (2026-09-09) failed with 401 at `az acr import` because
    the source was given by login server, which the PROD registry fetches
    anonymously (the DEV registry has anonymous pull and the admin user
    disabled). Naming the source registry by its Azure resource ID makes the
    import use the caller's ARM RBAC - AcrPull on DEV, Data Importer on PROD -
    with no credential, admin user, or anonymous pull."""
    job = _job(DEPLOY, "deploy-prod")
    body = _steps_text(job)
    line = next(l for l in body.splitlines() if "az acr import" in l)
    assert '--registry "$SRC_REGISTRY_ID"' in line, "source registry must be passed by resource ID"
    assert "Microsoft.ContainerRegistry/registries/${DEV_REGISTRY}" in body
    assert "resourceGroups/${DEV_RG}/providers" in body
    assert 'SRC="${IMAGE_REPO}@${DEV_DEPLOYED_DIGEST}"' in body,         "with --registry the source is the bare repo@digest"
    for banned in ("--username", "--password", "admin-enabled", "anonymous-pull", "acr login"):
        assert banned not in body, f"import must not use credentials/anonymous pull: {banned}"


# ── the candidate pipeline ───────────────────────────────────────────────────

def test_a_candidate_reaches_the_registry_only_after_its_smoke_test():
    push = _job(CONTAINER, "push-to-dev-acr")
    assert push["needs"] == "build-and-smoke"


def test_the_candidate_push_targets_the_dev_registry_only():
    body = _steps_text(_job(CONTAINER, "push-to-dev-acr"))
    assert "acrdocuactiondev" in body or "DEV_REGISTRY" in body
    assert "acrdocuactionprod" not in body, (
        "the candidate build must never push to the production registry")


def test_the_candidate_workflow_captures_a_digest():
    body = _steps_text(_job(CONTAINER, "push-to-dev-acr"))
    assert "digest" in body and "GITHUB_OUTPUT" in body


def test_the_candidate_workflow_never_deploys():
    """Building and pushing an image must not touch an App Service.

    Asserted over what the jobs RUN, not over the file text: the workflow
    explains the zip defect in its own header, and a whole-file search would
    flag that explanation as the defect it describes.
    """
    doc = _doc(CONTAINER)
    assert set(doc["jobs"]) == {"build-and-smoke", "push-to-dev-acr"}
    for name in doc["jobs"]:
        body = _steps_text(_job(CONTAINER, name))
        assert "az webapp" not in body, (
            f"{name} runs an `az webapp` command; building a candidate must "
            f"never change what an App Service runs")


def test_the_image_is_tagged_with_commit_identity_not_latest():
    body = _steps_text(_job(CONTAINER, "build-and-smoke"))
    assert "git rev-parse" in body
    assert ":latest" not in _text(CONTAINER), (
        "'latest' is not an immutable release identifier")


def test_the_smoke_test_actually_proves_the_app_serves_traffic():
    body = _steps_text(_job(CONTAINER, "build-and-smoke"))
    assert "/health" in body
    assert "pdf_available" in body, "the native PDF stack is the point of this image"
    assert re.search(r"find / -name \"\.env\"", body), "the image must be checked for baked secrets"


# ── deployment identity ──────────────────────────────────────────────────────
#
# The workflows used to authenticate with `secrets.AZURE_CREDENTIALS`, a
# long-lived client-secret JSON blob. No such secret existed, so every job that
# touched Azure failed at its first step. It was replaced with GitHub OIDC
# rather than by creating the missing secret: this repository is PUBLIC, and a
# standing client secret that can reach Azure is exactly the thing that must not
# be sitting in it.

def _login_step(path: str, job: str) -> dict:
    for step in _job(path, job)["steps"]:
        if str(step.get("uses", "")).startswith("azure/login"):
            return step
    raise AssertionError(f"{job} in {path} has no azure/login step")


@pytest.mark.parametrize("path,job", [
    (DEPLOY, "deploy-dev"),
    (CONTAINER, "push-to-dev-acr"),
])
def test_dev_azure_login_is_oidc_and_stores_no_client_secret(path, job):
    """A stored secret is a credential that outlives the run that used it."""
    with_ = _login_step(path, job)["with"]
    assert "creds" not in with_, (
        "`creds:` is the long-lived client-secret form; DEV authenticates by "
        "federated OIDC, which produces a token that expires with the job")
    assert {"client-id", "tenant-id", "subscription-id"} <= set(with_)
    assert "AZURE_CLIENT_SECRET" not in _text(path)


@pytest.mark.parametrize("path,job", [
    (DEPLOY, "deploy-dev"),
    (CONTAINER, "push-to-dev-acr"),
])
def test_the_oidc_job_can_mint_a_token_and_is_bound_to_the_dev_environment(path, job):
    """Both halves matter. `id-token: write` is what lets the job mint a token
    at all; `environment: development` is what makes that token acceptable to
    Azure, because the federated credential is bound to the subject
    `repo:DocuAction/docuaction-backend:environment:development`. Drop the
    environment and the trust boundary widens to every branch in the repo."""
    j = _job(path, job)
    assert j["permissions"]["id-token"] == "write"
    assert j["environment"] == "development"


def test_production_uses_its_own_dedicated_oidc_identity_not_a_stored_secret():
    """deploy-prod authenticates by OIDC as the DEDICATED production identity,
    not the old fail-closed `secrets.AZURE_CREDENTIALS` and not the DEV
    identity. The DEV/PROD split is the ENVIRONMENT: both jobs reference
    `vars.AZURE_CLIENT_ID`, but deploy-prod declares `environment: production`,
    so the value resolves to the production-environment client id, and the
    federated credential's subject is bound to `…:environment:production`
    (gated by the required reviewer). No stored client secret on this path."""
    with_ = _login_step(DEPLOY, "deploy-prod")["with"]
    assert "creds" not in with_, "the long-lived AZURE_CREDENTIALS form must be gone"
    assert {"client-id", "tenant-id", "subscription-id"} <= set(with_)
    assert "AZURE_CREDENTIALS" not in _text(DEPLOY)
    assert "AZURE_CLIENT_SECRET" not in _text(DEPLOY)
    prod = _job(DEPLOY, "deploy-prod")
    assert prod["permissions"]["id-token"] == "write"
    assert prod["environment"] == "production"
    assert prod["concurrency"]["group"] == "docuaction-prod-release"


# ── the migration steps must be able to run at all ───────────────────────────

def _step_named(path: str, job: str, needle: str) -> dict:
    for step in _job(path, job)["steps"]:
        if needle.lower() in str(step.get("name", "")).lower():
            return step
    raise AssertionError(f"no step matching {needle!r} in {job}")


def test_the_deploy_job_checks_out_the_source_it_runs_alembic_from():
    """`alembic` needs alembic.ini and alembic/versions on disk. Without a
    checkout the migration step fails after the rollback point is captured and
    before the image changes - the worst place in the sequence to discover it."""
    steps = _job(DEPLOY, "deploy-dev")["steps"]
    idx = {str(s.get("uses", "")).split("@")[0]: i for i, s in enumerate(steps)}
    assert "actions/checkout" in idx, "deploy-dev never checks out the source"
    assert idx["actions/checkout"] < next(
        i for i, s in enumerate(steps)
        if "alembic" in (s.get("run") or "")), "checkout must precede alembic"


def test_migrations_name_the_runtime_role_they_grant_to():
    """20260830_run_lifecycle grants column-level UPDATE to the runtime role and
    REFUSES if that role owns the table, because an owner can already update
    every column and the grant would enforce nothing. The migration connection
    is the owner, so without DB_APP_ROLE the upgrade aborts."""
    step = _step_named(DEPLOY, "deploy-dev", "Run approved migrations")
    assert step.get("env", {}).get("DB_APP_ROLE") == "docuaction_app"


def test_an_unreadable_alembic_revision_stops_the_deployment():
    """Deploying a new image without knowing the schema revision it is landing
    on leaves nothing to roll back to."""
    body = _step_named(DEPLOY, "deploy-dev", "Capture the current Alembic")["run"]
    assert "alembic current" in body
    assert "||" not in body, (
        "a swallowed failure here records no starting revision and lets the "
        "deployment continue anyway")


# ── the pipeline must only read inputs it declares ───────────────────────────

def _dispatch_inputs(path: str) -> set:
    """The workflow_dispatch inputs a workflow declares.

    PyYAML is YAML 1.1, where the bare key `on` parses as the boolean True
    rather than the string "on" - hence the fallback. Reading doc["on"] here
    would raise KeyError on every workflow in this repository.
    """
    doc = _doc(path)
    trigger = doc.get("on", doc.get(True)) or {}
    return set((trigger.get("workflow_dispatch") or {}).get("inputs") or {})


@pytest.mark.parametrize("path", [DEPLOY, CONTAINER])
def test_every_input_reference_names_a_declared_input(path):
    """build-and-test read `github.event.inputs.tag` where only `image_tag` was
    declared. An undeclared input is not an error anywhere in GitHub Actions:
    the expression evaluates to empty, the `|| github.ref` fallback silently
    took over, and the job verified whatever branch the dispatch was started
    from instead of the release being deployed. Nothing failed, and a
    deployment that tests the wrong source reports success just as loudly as
    one that tests the right source - which is why this is asserted rather
    than read.
    """
    declared = _dispatch_inputs(path)
    referenced = set(re.findall(
        r"(?:github\.event\.)?inputs\.([A-Za-z_][A-Za-z0-9_-]*)", _text(path)))
    undeclared = referenced - declared
    assert not undeclared, (
        f"{os.path.basename(path)} reads workflow input(s) it never declares: "
        f"{sorted(undeclared)} (declared: {sorted(declared)})")


# ── an image-only deployment must not need a database ────────────────────────

def test_an_image_only_deployment_touches_no_database():
    """With run_migrations=false the deploy job must open no PostgreSQL
    connection at all.

    The revision-capture step used to run unconditionally, so EVERY deployment
    required MIGRATION_DATABASE_URL and DB connectivity - including image-only
    ones that change no schema. GitHub-hosted runners have no route to the DEV
    database: its firewall lists App Service outbound addresses only. The job
    therefore died at that step, before the image changed, collecting a
    revision nobody was going to use.

    Migrations are run out of band through the authorised DBA path. Anything
    here that speaks to the database must say so by being gated on
    run_migrations, so that the image-only path stays database-free.
    """
    offenders = []
    for step in _job(DEPLOY, "deploy-dev")["steps"]:
        body = (step.get("run") or "")
        if "alembic" in body or "MIGRATION_DATABASE_URL" in body:
            if "run_migrations" not in str(step.get("if") or ""):
                offenders.append(step.get("name"))
    assert not offenders, (
        f"deploy-dev step(s) {offenders} reach the database but are not gated "
        f"on run_migrations, so an image-only deployment would still need "
        f"database connectivity it does not have")


def test_the_migration_path_is_still_fail_closed_when_requested():
    """Gating must not have loosened the migration path itself: when migrations
    ARE requested they still run as the schema owner, still name the runtime
    role, and still refuse to swallow a failed revision read."""
    body = _step_named(DEPLOY, "deploy-dev", "Capture the current Alembic")["run"]
    assert "alembic current" in body
    assert "||" not in body, "a swallowed failure records no starting revision"
    migrate = _step_named(DEPLOY, "deploy-dev", "Run approved migrations")
    assert migrate.get("env", {}).get("DB_APP_ROLE") == "docuaction_app"
    assert "MIGRATION_DATABASE_URL" in (migrate.get("run") or "")


def test_an_image_only_deployment_needs_no_repository_checkout():
    """The checkout exists for Alembic - the job's own comment says so - and it
    resolves `image_tag`, which is the ACR tag: a SHORT commit sha. Only a full
    40-character sha is treated as a commit by actions/checkout; a short one is
    looked up as a branch or tag name, and no ref named `62a9273` exists. So on
    an image-only deployment this step failed on a source tree nothing was
    going to read."""
    for step in _job(DEPLOY, "deploy-dev")["steps"]:
        uses = str(step.get("uses") or "")
        if uses.startswith("actions/checkout") or uses.startswith("actions/setup-python"):
            assert "run_migrations" in str(step.get("if") or ""), (
                f"{step.get('name')!r} runs on an image-only deployment, which "
                f"needs neither the source tree nor Python")


def test_image_tag_is_never_used_as_a_git_ref_outside_the_migration_path():
    """`image_tag` is an ACR tag whose value is a SHORT commit sha. Handing it
    to actions/checkout fails, because only a full 40-character sha is treated
    as a commit; anything else is looked up as a branch or tag name. Any
    ungated checkout must therefore resolve a real git ref."""
    for job in ("build-and-test", "deploy-dev"):
        for step in _job(DEPLOY, job)["steps"]:
            if not str(step.get("uses") or "").startswith("actions/checkout"):
                continue
            ref = str((step.get("with") or {}).get("ref") or "")
            if "image_tag" in ref:
                assert "run_migrations" in str(step.get("if") or ""), (
                    f"{job}/{step.get('name')!r} checks out image_tag, an ACR "
                    f"tag rather than a git ref, on a path that always runs")


# ── the release identity must never be able to read application secrets ──────

def _dev_steps():
    return _job(DEPLOY, "deploy-dev")["steps"]


def test_dev_deployment_never_uses_the_cli_that_reads_application_settings():
    """`az webapp config container set` rewrites the DOCKER_REGISTRY_SERVER_*
    APPLICATION SETTINGS alongside linuxFxVersion, so it invokes
    Microsoft.Web/sites/config/list/action against /config/appsettings - the
    action that returns secret VALUES. The deployment identity does not hold it
    and must not: granting it would let a release job read every credential the
    application has. Run 33523427434 failed on exactly that, and the fix was to
    stop needing the permission rather than to grant it."""
    # Comment-stripped, per _steps_text: the workflow EXPLAINS this defect in
    # prose right next to the fix, and a naive substring search would flag the
    # explanation as the defect.
    body = _steps_text(_job(DEPLOY, "deploy-dev"))
    assert "webapp config container set" not in body, (
        "deploy-dev uses `az webapp config container set`, which reads "
        "/config/appsettings and needs config/list/action")


@pytest.mark.parametrize("needle", ["config/appsettings", "webapp config appsettings"])
def test_dev_deployment_never_touches_the_appsettings_resource(needle):
    """linuxFxVersion lives on /config/web. /config/appsettings is a different
    resource holding secret values, and nothing in a container release has any
    business reading it."""
    body = _steps_text(_job(DEPLOY, "deploy-dev"))   # comments stripped
    assert needle not in body, (
        f"deploy-dev references {needle!r} in an executed command; the image "
        f"lives on /config/web and this identity cannot read appsettings")


def test_the_image_change_and_the_rollback_both_patch_web_config():
    """Both mutations use the same least-privilege path, so the rollback cannot
    be the thing that fails when it is needed most - which is what would have
    happened before: it used the same over-privileged CLI as the deploy, so a
    mid-deployment failure would have left DEV on the new image with no
    automatic way back."""
    deploy = _step_named(DEPLOY, "deploy-dev", "Point DEV at the candidate image")["run"]
    rollback = _step_named(DEPLOY, "deploy-dev", "Roll back to the previous image")["run"]
    for name, body in (("deploy", deploy), ("rollback", rollback)):
        assert "az rest --method PATCH" in body, f"{name} does not PATCH directly"
        assert "/config/web?api-version=" in body, f"{name} does not target /config/web"
        assert "linuxFxVersion" in body, f"{name} does not set linuxFxVersion"


def test_rollback_restores_the_captured_value_verbatim():
    """The captured value includes its `DOCKER|` prefix, because that is how
    linuxFxVersion is stored. Restoring it unmodified is what makes the rollback
    byte-exact; the previous form stripped the prefix only to satisfy the CLI
    that needed the appsettings read."""
    body = _step_named(DEPLOY, "deploy-dev", "Roll back to the previous image")["run"]
    assert "${PREV#DOCKER|}" not in body, (
        "the rollback strips the DOCKER| prefix, so it no longer restores the "
        "exact value that was captured")
    assert "${PREV}" in body


def test_the_deployment_emits_no_secret_values_to_the_log():
    """A workflow log is readable by anyone with repository access."""
    for step in _dev_steps():
        for line in (step.get("run") or "").splitlines():
            stripped = line.strip()
            if stripped.startswith("#") or not stripped.startswith("echo"):
                continue
            assert "secrets." not in stripped, (
                f"{step.get('name')!r} echoes a secret expression: {stripped!r}")


def test_the_acceptance_probe_targets_a_route_the_application_defines():
    """The probe asserted an anonymous caller is refused, but aimed at
    /api/tefca/arc/entities - which the ARC router does not serve. It defines
    /entities/{entity_id}/verification-coverage, NOT an /entities collection, so
    the probe got 404 instead of 401 and rolled back a candidate that had
    already deployed and reported healthy (run 33534309456).

    The path must be CONCRETE - no {placeholders} - because the probe sends a
    fixed URL with no ids to substitute. Matching only the first segment is not
    enough: that is what made `entities` look valid when it is merely the prefix
    of a parameterised route.
    """
    import re
    body = _steps_text(_job(DEPLOY, "deploy-dev"))
    probe = next(l for l in body.splitlines()
                 if "http_code" in l and "/api/tefca/arc/" in l)
    path = re.search(r"/api/tefca/arc/([^\"'\s)]*)", probe).group(1)
    src = io.open(os.path.join(REPO, "app", "tefca_registry", "review_routes.py"),
                  encoding="utf-8").read()
    declared = re.findall(r'@router\.(?:get|post|put|patch|delete)\("/([^"]*)"', src)
    concrete = {r for r in declared if "{" not in r}
    assert path in concrete, (
        f"the acceptance probe hits /api/tefca/arc/{path}, which is not a "
        f"concrete route on the ARC router. Concrete routes: {sorted(concrete)}")


# ── the controlled migration gate (DEV Postgres is unreachable from CI) ──────
#
# GitHub-hosted runners cannot reach docuaction-db-dev.postgres.database.azure.com
# - its firewall trusts only the docuaction-dev App Service's own outbound IPs,
# confirmed by direct comparison, and this pipeline does not widen that.
# migration-gate is what stands between "cannot verify the schema" and
# deploying anyway; these tests pin its shape so a future edit cannot silently
# turn it into an assume-it's-fine no-op.

def test_migration_preflight_reports_readable_rather_than_only_failing():
    """A connection timeout from CI is an expected, routine result of the
    network boundary above, not a workflow defect - it must be reported as
    data (readable=false) for migration-gate to act on, not just a failed
    step with a stack trace."""
    body = _steps_text(_job(MIGRATION_PREFLIGHT, "preflight"))
    assert "OperationalError" in body, (
        "the connection step must distinguish an unreachable DEV Postgres "
        "from any other failure")
    assert "readable=false" in body
    assert "readable=true" in body
    doc = _doc(MIGRATION_PREFLIGHT)
    trigger = doc.get("on", doc.get(True))  # PyYAML 1.1: bare `on` parses as True
    call_outputs = trigger["workflow_call"]["outputs"]
    assert "readable" in call_outputs


def test_target_revision_reaches_python_through_the_environment_not_string_interpolation():
    """CodeRabbit (PR #112, CWE-94): $TARGET used to be spliced as a literal
    into a `python -c "..."` source string -- bash interpolates ${TARGET}
    into the double-quoted heredoc before Python ever sees it, so a
    target_revision value containing a single quote could break out of the
    Python string literal and inject code. inputs.target_revision (the
    original source of $TARGET) is workflow_dispatch input, genuinely
    caller-supplied, not a trusted context value. Verifies the fix: the
    value now reaches Python only via os.environ, never spliced into the
    script's source text."""
    body = _steps_text(_job(MIGRATION_PREFLIGHT, "preflight"))
    assert "sd.get_revision(os.environ['TARGET_REVISION_FOR_PY'])" in body
    assert "sd.get_revision('${TARGET}')" not in body, "must not reintroduce the string-interpolation form"
    assert "sd.get_revision(f'" not in body and 'sd.get_revision(f"' not in body


def test_frontend_checkout_step_has_exactly_one_with_block_including_persist_credentials():
    """CodeRabbit (PR #112): an earlier automated persist-credentials pass
    inserted a SECOND `with:` key into this step (its original with: block,
    repository/token/path, sits after `continue-on-error:`, not immediately
    after `uses:`, which that script's detection didn't anticipate). YAML
    permits the duplicate key syntactically -- PyYAML silently keeps only
    the LAST mapping, so the bug wasn't a parse error, it was
    persist-credentials being silently discarded while the file still
    "parsed fine". Raw-text check (not yaml.safe_load) because the loader
    itself can't detect the duplicate -- it would only let it keep winning."""
    text = _text(SECURITY_NIGHTLY)
    assert text.count("Checkout frontend (required second target)") == 1
    idx = text.index("Checkout frontend (required second target)")
    step_block = text[idx:idx + 400]
    assert step_block.count("with:") == 1, "the frontend checkout step must have exactly one with: block"
    doc = _doc(SECURITY_NIGHTLY)
    frontend_step = next(s for s in doc["jobs"]["security-scan"]["steps"]
                         if s.get("name") == "Checkout frontend (required second target)")
    assert frontend_step["with"]["persist-credentials"] is False
    assert frontend_step["with"]["repository"] == "DocuAction/docuaction-frontend"


def test_deploy_cannot_run_without_the_migration_gates_permission():
    """deploy must not be reachable except through migration-gate saying so -
    otherwise an unreadable or mismatched DEV schema would silently be
    deployed against."""
    dev_release = _doc(DEV_RELEASE)
    deploy = dev_release["jobs"]["deploy"]
    needs = deploy["needs"]
    assert "migration-gate" in (needs if isinstance(needs, list) else [needs])
    assert "needs.migration-gate.outputs.proceed" in deploy["if"]


def test_the_stop_message_is_exact():
    """Pinned verbatim - this is what an operator greps for and what they are
    told to look for in the run summary."""
    body = _steps_text(_job(DEV_RELEASE, "migration-gate"))
    assert "DEV DATABASE MIGRATION REQUIRED — CONTROLLED DBA/AZURE EXECUTION REQUIRED" in body


def test_migration_gate_never_auto_proceeds_on_a_confirmed_mismatch():
    """Even if migration-check somehow WERE readable and found a real
    revision mismatch, the gate must still stop - Option D means every
    schema change is a controlled, human-authorised step for now, not
    something this pipeline runs by itself.

    Verified structurally, not by a keyword search: the script is written as
    two early-exit branches (each ending `exit 0`) that are the ONLY places
    allowed to set proceed=true, followed by a fallback that always sets
    proceed=false and exits 1. A future edit that adds a third way to reach
    proceed=true, or that lets MIGRATION_NEEDED="true" fall into an
    early-exit branch, breaks this test.
    """
    decide = next(s for s in _job(DEV_RELEASE, "migration-gate")["steps"]
                  if s.get("id") == "decide")["run"]
    lines = [l for l in decide.splitlines() if l.strip() and not l.strip().startswith("#")]

    true_line_idxs = [i for i, l in enumerate(lines) if 'proceed=true' in l]
    false_line_idxs = [i for i, l in enumerate(lines) if 'proceed=false' in l]

    assert len(true_line_idxs) == 2, (
        f"expected exactly two proceed=true sites (not-needed, and explicit "
        f"operator confirmation), found {len(true_line_idxs)}")
    assert len(false_line_idxs) == 1, (
        "expected exactly one fallback that sets proceed=false")
    assert all(t < false_line_idxs[0] for t in true_line_idxs), (
        "both proceed=true branches must be resolved (and exit 0) before the "
        "single proceed=false fallback - the fallback must be unconditional, "
        "not one arm of a still-open if/else")

    fallback_and_after = "\n".join(lines[false_line_idxs[0]:])
    assert "exit 1" in fallback_and_after, (
        "the fallback branch must actually fail the job, not just log a message")


def test_the_confirmation_input_does_not_trigger_a_migration_itself():
    """migration_confirmed_current is a human's attestation that they already
    checked - not a request for this pipeline to run alembic upgrade head.
    run_migrations must stay false on that path; the actual migration only
    ever happens out-of-band, per the runbook."""
    dev_release = _doc(DEV_RELEASE)
    trigger = dev_release.get("on", dev_release.get(True))  # PyYAML 1.1 quirk
    inputs = trigger["workflow_dispatch"]["inputs"]
    assert "migration_confirmed_current" in inputs
    assert inputs["migration_confirmed_current"]["type"] == "boolean"

    body = _steps_text(_job(DEV_RELEASE, "migration-gate"))
    confirmed_branch = body.split('CONFIRMED" = "true"')[1].split("exit 0")[0]
    assert 'run_migrations=false' in confirmed_branch


# ── health-wait / provenance race (run 35162134889) ─────────────────────────
#
# Run 35162134889 rolled back a good candidate: the "Wait for a healthy
# start" step accepted the FIRST 200 from /health, regardless of which
# container answered, then a separate one-shot step read /tmp/h.json and
# found no git_sha - because the still-warm OUTGOING container (which
# predates git_sha in /health entirely) answered first, not the candidate.
# PROD's equivalent step already defends against this class of race
# (three consecutive 200s, with an explicit comment naming the same failure
# mode); DEV's had no equivalent defense at all. These pin the fix.

def test_health_wait_checks_git_sha_inside_the_retry_loop_not_after():
    """The candidate's own identity must be polled FOR, not assumed from the
    first 200. If the case/break on a matching git_sha sits outside the
    `for ... done` loop, a stale answer from the outgoing container during
    the Azure transition window is accepted as success - exactly what
    happened in run 35162134889."""
    body = _step_named(DEPLOY, "deploy-dev", "Wait for the candidate itself to be live")["run"]
    loop_start = body.index("for i in $(seq 1 40); do")
    loop_end = body.index("\ndone", loop_start)
    loop_body = body[loop_start:loop_end]
    assert "curl" in loop_body, "the loop no longer probes /health at all"
    assert '"$IMAGE_TAG"*) echo "candidate live' in loop_body, (
        "the git_sha match-and-break must be INSIDE the polling loop, so a "
        "stale answer from the outgoing container is retried, not accepted")
    assert "break" in loop_body


def test_health_wait_stays_bounded():
    """The retry bound must stay finite - a candidate that never reports its
    own commit (a genuinely broken image) must still fail the deployment,
    not hang forever."""
    body = _step_named(DEPLOY, "deploy-dev", "Wait for the candidate itself to be live")["run"]
    assert "seq 1 40" in body, "the bounded retry count changed or was removed"
    assert "sleep 15" in body


def test_provenance_gate_reads_the_polled_result_not_a_fresh_probe():
    """The provenance gate must consume the SAME poll the health-wait step
    already ran to completion (or exhaustion), not re-parse /tmp/h.json on
    its own - a second, independent read could still race the container
    swap even if the first one is fixed."""
    health = _step_named(DEPLOY, "deploy-dev", "Wait for the candidate itself to be live")["run"]
    gate = _step_named(DEPLOY, "deploy-dev", "Runtime reports the deployed commit")["run"]
    assert "seen_git_sha" in health and 'echo "seen_git_sha=$SEEN"' in health
    assert "steps.health.outputs.seen_git_sha" in gate
    assert "open('/tmp/h.json')" not in gate, (
        "the provenance gate must not independently re-read /tmp/h.json - "
        "that reintroduces the exact race this fix closes")


def test_provenance_gate_still_rejects_unknown_missing_and_a_wrong_sha():
    """The fix must not have widened what counts as a pass: an image that
    never reports a commit, or reports someone else's, still fails."""
    gate = _step_named(DEPLOY, "deploy-dev", "Runtime reports the deployed commit")["run"]
    assert "unknown|missing)" in gate and "exit 1" in gate
    lines = gate.splitlines()
    catch_all = [i for i, line in enumerate(lines) if line.strip().startswith("*)")]
    assert catch_all, "no catch-all branch for a mismatched git_sha"
    assert "exit 1" in lines[catch_all[0]]


def test_rollback_is_unaffected_by_the_health_wait_fix():
    """The rollback step's own trigger and target must be untouched by this
    fix - it still fires on any failure() in this job and restores the
    captured previous image verbatim."""
    rollback = _step_named(DEPLOY, "deploy-dev", "Roll back to the previous image")
    assert rollback.get("if", "").startswith("failure()")
    assert "${PREV}" in rollback["run"]


def test_nightly_conclusion_follows_release_gate_and_frontend_coverage():
    """FS-15 (2026-12-05): the nightly printed "Release gate FAIL" and dropped the
    frontend target (no FRONTEND_REPO_TOKEN) while the job ended green. The scan
    step must not be continue-on-error, and a final always() verdict step must
    fail on a non-zero gate exit or a missing/failed frontend checkout."""
    doc = _doc(SECURITY_NIGHTLY)
    steps = doc["jobs"]["security-scan"]["steps"]
    scan = next(s for s in steps if s.get("name") == "Run full security scan")
    assert not scan.get("continue-on-error"), "the gate result must not be swallowed"
    assert "gate_rc=" in scan["run"]
    verdict = steps[-1]
    assert verdict.get("name") == "Coverage and release-gate verdict"
    assert verdict.get("if") == "always()"
    assert "steps.scan.outputs.gate_rc" in verdict["env"]["GATE_RC"]
    assert "steps.fe_token.outputs.present" in verdict["env"]["FE_TOKEN"]
    assert "BLOCKED" in verdict["run"] and 'exit "$fail"' in verdict["run"]
    install = next(s for s in steps if str(s.get("name", "")).startswith("Install Gitleaks"))
    assert "8.18.4" not in install["run"] and "env" in install
    assert "gitleaks git --help" in install["run"] and "sha256sum -c" in install["run"]
