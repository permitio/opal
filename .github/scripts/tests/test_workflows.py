"""Facts about .github/workflows that the repository relies on: permissions,
pinned actions, checkouts without stored credentials, the jobs the CI check
needs, and the release's Python and PyPI environment.

A change that breaks one of them fails here. A deliberate change, such
as a new job or a new write permission, also edits the fact pinned here.
"""

import re
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / "workflows"
WORKFLOW_FILES = sorted(WORKFLOWS.glob("*.y*ml"))

# The required checks of the branch ruleset: the job names, per workflow.
REQUIRED_CHECKS = {"tests.yml": "CI", "pre-commit.yml": "pre-commit"}

# The jobs that the CI job of tests.yml needs, and of them the ones that run on pull requests
# only. Adding a job to tests.yml means adding it here and to the CI job's needs.
CI_NEEDS = {
    "build",
    "e2e-tests",
    "e2e-tests-alpine",
    "binary-stages",
    "secrets",
    "dependency-review",
    "vuln",
}
CI_PULL_REQUEST_JOBS = {"dependency-review", "vuln"}

# Every write permission a job has: (workflow, job, scope).
WRITE_PERMISSIONS = {
    ("tests.yml", "dependency-review", "pull-requests"),
    ("on_release.yml", "publish_python_packages", "contents"),
    ("on_release.yml", "publish_python_packages", "id-token"),
    ("on_release.yml", "publish_docker_images", "id-token"),
    ("rebuild_images.yml", "publish", "id-token"),
}

SHA_PIN = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
USES_LINE = re.compile(r"^\s*(?:-\s+)?uses:\s*(?P<ref>\S+)(?P<rest>.*)$")
VERSION_COMMENT = re.compile(r"^\s+#\s+v\d+\.\d+\.\d+\s*$")


def load(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def steps_of(job: dict) -> list[dict]:
    return job.get("steps") or []


def all_jobs():
    """Each job of every workflow, as (workflow file name, job id, job)."""
    for path in WORKFLOW_FILES:
        for job_id, job in load(path)["jobs"].items():
            yield path.name, job_id, job


def all_uses(workflow: dict) -> list[str]:
    """Every uses: value of a workflow, of its jobs and of their steps."""
    found = []
    for job in workflow["jobs"].values():
        if "uses" in job:
            found.append(job["uses"])
        found.extend(step["uses"] for step in steps_of(job) if "uses" in step)
    return found


def setup_python_versions(job: dict) -> list:
    return [
        step.get("with", {}).get("python-version")
        for step in steps_of(job)
        if step.get("uses", "").startswith("actions/setup-python@")
    ]


def image_gate_runs(job: dict) -> list[str]:
    """The run: of each step of a job that runs .github/scripts/image_gate.py."""
    return [
        step["run"] for step in steps_of(job) if "image_gate.py" in step.get("run", "")
    ]


def environment_name(job: dict) -> str | None:
    environment = job.get("environment")
    if isinstance(environment, dict):
        return environment.get("name")
    return environment


def test_finds_the_workflows():
    assert {path.name for path in WORKFLOW_FILES} >= {
        "tests.yml",
        "pre-commit.yml",
        "security.yml",
        "on_release.yml",
        "docs-build.yml",
    }


@pytest.mark.parametrize("path", WORKFLOW_FILES, ids=lambda path: path.name)
def test_every_workflow_sets_read_only_top_level_permissions(path):
    workflow = load(path)

    assert "permissions" in workflow, f"{path.name} has no top-level permissions"
    permissions = workflow["permissions"]
    assert isinstance(permissions, dict), f"{path.name}: permissions: {permissions!r}"
    assert set(permissions.values()) <= {"read", "none"}, f"{path.name}: {permissions}"


@pytest.mark.parametrize(
    ("workflow", "job_id", "job"),
    list(all_jobs()),
    ids=[f"{name}:{job_id}" for name, job_id, _ in all_jobs()],
)
def test_every_job_sets_its_permissions(workflow, job_id, job):
    assert "permissions" in job, f"{workflow}: job {job_id} has no permissions block"
    assert isinstance(
        job["permissions"], dict
    ), f"{workflow}: {job_id}: {job['permissions']!r}"


def test_only_the_known_jobs_can_write():
    writes = {
        (workflow, job_id, scope)
        for workflow, job_id, job in all_jobs()
        for scope, level in job["permissions"].items()
        if level == "write"
    }

    assert writes == WRITE_PERMISSIONS


@pytest.mark.parametrize("path", WORKFLOW_FILES, ids=lambda path: path.name)
def test_every_remote_action_is_pinned_to_a_commit_with_its_version(path):
    lines = path.read_text().splitlines()
    uses_lines = [match for line in lines if (match := USES_LINE.match(line))]

    assert sorted(match["ref"] for match in uses_lines) == sorted(
        all_uses(load(path))
    ), "a uses: in a form this test does not read"
    for match in uses_lines:
        ref = match["ref"]
        if ref.startswith("./"):
            continue
        assert SHA_PIN.match(
            ref
        ), f"{path.name}: {ref} is not pinned to a full commit SHA"
        assert VERSION_COMMENT.match(
            match["rest"]
        ), f"{path.name}: {ref} has no '# vX.Y.Z' comment on its line"


def test_one_version_of_an_action_is_one_commit():
    commits: dict[tuple[str, str], set[str]] = {}
    for path in WORKFLOW_FILES:
        for line in path.read_text().splitlines():
            match = USES_LINE.match(line)
            if not match or match["ref"].startswith("./"):
                continue
            action, sha = match["ref"].split("@")
            version = match["rest"].strip().lstrip("#").strip()
            commits.setdefault((action, version), set()).add(sha)

    assert {key: shas for key, shas in commits.items() if len(shas) > 1} == {}


@pytest.mark.parametrize("path", WORKFLOW_FILES, ids=lambda path: path.name)
def test_every_checkout_keeps_no_credentials(path):
    for job_id, job in load(path)["jobs"].items():
        for step in steps_of(job):
            if not step.get("uses", "").startswith("actions/checkout@"):
                continue
            assert (
                step.get("with", {}).get("persist-credentials") is False
            ), f"{path.name}: a checkout in {job_id} does not set persist-credentials: false"


@pytest.mark.parametrize(("file_name", "check"), REQUIRED_CHECKS.items())
def test_the_required_checks_keep_their_names(file_name, check):
    jobs = load(WORKFLOWS / file_name)["jobs"]

    assert check in {job.get("name", job_id) for job_id, job in jobs.items()}


class TestCiJob:
    """The CI job of tests.yml, the check that the ruleset requires.

    It hands the results of the jobs it needs to ci-aggregate.sh.
    """

    @pytest.fixture
    def jobs(self):
        return load(WORKFLOWS / "tests.yml")["jobs"]

    @pytest.fixture
    def env(self, jobs):
        steps = [
            step
            for step in steps_of(jobs["ci"])
            if "ci-aggregate.sh" in step.get("run", "")
        ]
        assert len(steps) == 1, "the CI job runs .github/scripts/ci-aggregate.sh once"
        return steps[0]["env"]

    def test_needs_every_other_job(self, jobs):
        assert set(jobs["ci"]["needs"]) == set(jobs) - {"ci"}

    def test_needs_the_pinned_jobs(self, jobs):
        assert set(jobs["ci"]["needs"]) == CI_NEEDS

    def test_runs_whatever_the_needed_jobs_did(self, jobs):
        assert jobs["ci"]["if"] == "always()"

    def test_expects_as_many_results_as_it_needs(self, jobs, env):
        assert int(env["EXPECTED_JOBS"]) == len(jobs["ci"]["needs"])

    def test_passes_the_results_and_the_event(self, env):
        assert env["NEEDS"] == "${{ toJSON(needs) }}"
        assert env["EVENT"] == "${{ github.event_name }}"

    def test_the_jobs_that_run_on_pull_requests_only(self, jobs, env):
        pull_request_jobs = set(env["PULL_REQUEST_JOBS"].split())

        assert pull_request_jobs == CI_PULL_REQUEST_JOBS
        for job_id in pull_request_jobs:
            assert jobs[job_id]["if"] == "github.event_name == 'pull_request'"

    def test_every_other_needed_job_runs_on_every_event(self, jobs, env):
        pull_request_jobs = set(env["PULL_REQUEST_JOBS"].split())
        conditional = {job_id for job_id in jobs["ci"]["needs"] if "if" in jobs[job_id]}

        assert (
            conditional == pull_request_jobs
        ), "ci-aggregate.sh fails a skipped job that is not in PULL_REQUEST_JOBS"

    def test_the_vuln_job_scans_the_published_ranges_with_vuln_sh(self, jobs):
        """vuln.sh resolves the packages' requirements at their floor and
        ceiling and fails on a fixable HIGH or CRITICAL vulnerability; the job
        only runs it."""
        runs = [step["run"] for step in steps_of(jobs["vuln"]) if "run" in step]

        assert runs == [".github/scripts/vuln.sh"]
        assert jobs["vuln"]["permissions"] == {"contents": "read"}


class TestImageGate:
    """tests.yml's E2E job gates the images it builds on Trivy and Grype."""

    @pytest.fixture
    def jobs(self):
        return load(WORKFLOWS / "tests.yml")["jobs"]

    def test_the_e2e_job_gates_the_images_it_builds(self, jobs):
        (gate,) = image_gate_runs(jobs["e2e-tests"])

        assert "permitio/opal-client:test" in gate
        assert "permitio/opal-server:test" in gate

    def test_the_e2e_checks_after_the_gate_still_run_when_only_the_gate_failed(
        self, jobs
    ):
        """A blocking finding fails the job, but the E2E still reports."""
        steps = steps_of(jobs["e2e-tests"])
        (index,) = [
            i for i, step in enumerate(steps) if "image_gate.py" in step.get("run", "")
        ]

        assert steps[index]["id"] == "gate"
        assert steps[index + 1 :]
        for step in steps[index + 1 :]:
            # Never after a cancel: a pull request's newer commit cancels its older run.
            assert step.get("if") == (
                "${{ !cancelled() && (success() || steps.gate.outcome == 'failure') }}"
            ), step


class TestRelease:
    """on_release.yml: the publish jobs' Python and the PyPI environment."""

    @pytest.fixture
    def jobs(self):
        return load(WORKFLOWS / "on_release.yml")["jobs"]

    @pytest.mark.parametrize(
        "job_id", ["publish_docker_images", "publish_python_packages"]
    )
    def test_the_publish_jobs_set_up_python_3_11(self, jobs, job_id):
        assert setup_python_versions(jobs[job_id]) == ["3.11"]

    def test_the_images_pass_the_gate_before_any_is_published(self, jobs):
        (gate,) = image_gate_runs(jobs["build_and_test"])

        assert "permitio/opal-client:test" in gate
        assert "permitio/opal-server:test" in gate
        assert "build_and_test" in jobs["publish_docker_images"]["needs"]

    def test_the_pypi_publish_job_runs_in_the_pypi_environment(self, jobs):
        publishers = {
            job_id
            for job_id, job in jobs.items()
            if any(
                step.get("uses", "").startswith("pypa/gh-action-pypi-publish@")
                for step in steps_of(job)
            )
        }

        assert publishers == {"publish_python_packages"}
        assert environment_name(jobs["publish_python_packages"]) == "pypi"

    def test_the_images_are_built_before_the_docker_hub_login(self, jobs):
        """The job logs in only once the archive is built, then copies it.

        The OIDC token lives for 10 minutes, shorter than an Alpine
        build.
        """
        steps = steps_of(jobs["publish_docker_images"])
        uses = [step.get("uses", "") for step in steps]
        (build,) = [
            i
            for i, ref in enumerate(uses)
            if ref.startswith("docker/build-push-action@")
        ]
        (login,) = [
            i for i, ref in enumerate(uses) if ref.startswith("docker/login-action@")
        ]

        assert build < login
        assert "push" not in steps[build]["with"]
        assert steps[build]["with"]["outputs"].startswith("type=oci,")


class TestRebuild:
    """rebuild_images.yml: the latest GA release's images (from 0.10.0 on) with
    their OS packages upgraded, built once, gated, tested, then copied."""

    @pytest.fixture
    def workflow(self):
        return load(WORKFLOWS / "rebuild_images.yml")

    @pytest.fixture
    def jobs(self, workflow):
        return workflow["jobs"]

    @pytest.fixture
    def published(self):
        """The (repository, suffix) of each image on_release.yml publishes."""
        legs = load(WORKFLOWS / "on_release.yml")["jobs"]["publish_docker_images"]
        return {
            (leg["repository"], leg["version_suffix"])
            for leg in legs["strategy"]["matrix"]["include"]
        }

    def test_runs_weekly_and_by_hand(self, workflow):
        triggers = workflow[True]

        assert set(triggers) == {"schedule", "workflow_dispatch"}
        assert set(triggers["workflow_dispatch"]["inputs"]) == {"tag", "dry-run"}

    @pytest.mark.parametrize("job_id", ["build", "test", "publish"])
    def test_covers_every_image_the_release_publishes(self, jobs, published, job_id):
        legs = jobs[job_id]["strategy"]["matrix"]["include"]

        assert {(leg["repository"], leg["suffix"]) for leg in legs} == published
        assert len(legs) == len(published)
        for leg in legs:
            assert leg["os"] == ("alpine" if leg["suffix"] == "-alpine" else "debian")

    def test_builds_an_overlay_of_the_release_image_without_cache(self, jobs):
        (build,) = [
            step
            for step in steps_of(jobs["build"])
            if step.get("uses", "").startswith("docker/build-push-action@")
        ]

        assert build["with"]["file"] == ".github/rebuild/Dockerfile"
        assert build["with"]["target"] == "rebuild-${{ matrix.os }}"
        assert build["with"]["no-cache"] is True
        assert build["with"]["platforms"] == "linux/amd64,linux/arm64"

    def test_both_platforms_pass_the_gate_before_anything_is_published(self, jobs):
        (gate,) = image_gate_runs(jobs["test"])

        assert '"$IMAGE" "$IMAGE-arm64"' in gate
        assert {"test", "stack"} <= set(jobs["publish"]["needs"])

    def test_publishes_the_tested_archive_never_with_a_release_push(self, jobs):
        release = load(WORKFLOWS / "on_release.yml")["jobs"]["publish_docker_images"]
        publish = jobs["publish"]

        assert publish["if"] == "${{ !inputs.dry-run }}"
        assert publish["concurrency"]["group"] == (
            "docker-hub-${{ matrix.repository }}${{ matrix.suffix }}"
        )
        assert release["concurrency"]["group"] == (
            "docker-hub-${{ matrix.repository }}${{ matrix.version_suffix }}"
        )
        assert publish["concurrency"]["cancel-in-progress"] is False
        assert release["concurrency"]["cancel-in-progress"] is False
        runs = "\n".join(step.get("run", "") for step in steps_of(publish))
        assert (
            'for tag in "$VERSION$SUFFIX-$DATE" "$VERSION$SUFFIX" "latest$SUFFIX"; do'
            in runs
        )
        assert "skopeo copy --all --preserve-digests" in runs


def test_no_workflow_reads_a_stored_docker_hub_credential():
    """Docker Hub tokens come from OIDC only; builds and scans pull
    anonymously."""
    for path in WORKFLOW_FILES:
        assert "DOCKERHUB_TOKEN" not in path.read_text(), path.name
        assert "DOCKERHUB_USERNAME" not in path.read_text(), path.name


def test_only_the_image_publish_jobs_log_in_to_docker_hub_and_through_oidc():
    logins = [
        (name, job_id, job, step)
        for name, job_id, job in all_jobs()
        for step in steps_of(job)
        if step.get("uses", "").startswith("docker/login-action@")
    ]

    assert {(name, job_id) for name, job_id, _, _ in logins} == {
        ("on_release.yml", "publish_docker_images"),
        ("rebuild_images.yml", "publish"),
    }
    for _, _, job, login in logins:
        assert environment_name(job) == "docker-hub"
        assert "password" not in login["with"]
        assert login["with"]["username"] == "${{ vars.DOCKERHUB_ORGANIZATION }}"
        assert login["env"]["DOCKERHUB_OIDC_CONNECTIONID"] == (
            "${{ vars.DOCKERHUB_OIDC_CONNECTIONID }}"
        )


def test_the_overlay_keeps_the_release_and_labels_it():
    dockerfile = (WORKFLOWS.parent / "rebuild" / "Dockerfile").read_text()

    for os_name, upgrade in [
        (
            "debian",
            "RUN apt-get update && apt-get upgrade -y && apt-get clean"
            " && rm -rf /var/lib/apt/lists/* && \\\n"
            "  python /opal/check_trust_store.py\n",
        ),
        ("alpine", "RUN apk upgrade --no-cache && python /opal/check_trust_store.py\n"),
    ]:
        stage = dockerfile.split(f"AS rebuild-{os_name}\n")[1].split("\n\n")[0]
        assert dockerfile.count(f"FROM ${{RELEASE_IMAGE}} AS rebuild-{os_name}\n") == 1
        assert upgrade in stage
        assert 'LABEL ac.opal.rebuilt-from="${RELEASE_IMAGE}"' in stage
        assert stage.rstrip().endswith("USER opal")
