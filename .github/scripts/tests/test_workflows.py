"""Facts about .github/workflows that the repository relies on: permissions,
pinned actions, checkouts without stored credentials, the jobs the CI check
needs, the Python that CI and the release run on, the release's jobs and
environments as the one path to PyPI, the Slack notices, the code owners
in .github/CODEOWNERS, what Dependabot updates and how it groups the
updates (.github/dependabot.yml), and what every workflow shares: the
strict shell, a timeout and a versioned runner on every job, the pull
request concurrency, and always() on the CI job only.

A change that breaks one of them fails here. A deliberate change, such
as a new job or a new write permission, also edits the fact pinned here.
"""

import ast
import os
import re
import shlex
import subprocess
from fnmatch import fnmatch, fnmatchcase
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / "workflows"
WORKFLOW_FILES = sorted(WORKFLOWS.glob("*.y*ml"))
ROOT = Path(__file__).resolve().parents[3]
PACKAGES = ROOT / "packages"

# The Python that CI tests the three packages on and the release builds them on: the classifier
# in packages/*/setup.py names it, and python_requires admits it and every later Python.
PACKAGES_PYTHON = "3.14"
PACKAGES_PYTHON_REQUIRES = '">=3.14"'

# The required checks of the branch ruleset: the job names, per workflow.
REQUIRED_CHECKS = {"tests.yml": "CI", "pre-commit.yml": "pre-commit"}

# The jobs that the CI job of tests.yml needs, and of them the ones that run on pull requests
# only. Adding a job to tests.yml means adding it here and to the CI job's needs.
CI_NEEDS = {
    "build",
    "e2e-tests",
    "git-cli-in-image",
    "e2e-scopes",
    "binary-stages",
    "secrets",
    "dependency-review",
    "vuln",
}
CI_PULL_REQUEST_JOBS = {"dependency-review", "vuln"}

# The images the release publishes: (Docker Hub repository, docker/Dockerfile target). Every image
# builds on Wolfi, in one variant.
RELEASE_IMAGES = {
    ("permitio/opal-client", "client"),
    ("permitio/opal-client-standalone", "client-standalone"),
    ("permitio/opal-client-cedar", "client-cedar"),
    ("permitio/opal-server", "server"),
}

# The release's and the rebuild's one check that the example stack works: OPA returns its data.
EXAMPLE_STACK_CHECK = ".github/scripts/example-stack-check.sh"

# An image repository named in a workflow, and the image names a workflow's shell loops go through.
IMAGE_REPOSITORY = re.compile(r"permitio/opal-[a-z][a-z-]*")
IMAGE_NAME_LOOP = re.compile(r"for name in ([^;]+); do")

# Every write permission a job has: (workflow, job, scope).
WRITE_PERMISSIONS = {
    ("tests.yml", "dependency-review", "pull-requests"),
    ("on_release.yml", "publish-packages", "id-token"),
    ("on_release.yml", "publish-images", "id-token"),
    ("on_release.yml", "attest-images", "id-token"),
    ("on_release.yml", "attest-images", "attestations"),
    ("rebuild_images.yml", "publish", "id-token"),
    ("rebuild_images.yml", "attest-images", "id-token"),
    ("rebuild_images.yml", "attest-images", "attestations"),
}

SHA_PIN = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
# An expression of a workflow, and in it a read of a context: context.NAME, context['NAME'] or
# context["NAME"], or the whole context, as in toJSON(secrets). Context names are case-insensitive.
EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)
CONTEXT_READ = (
    r"(?<![\w.-]){context}(?![\w-])(?:\s*\.\s*(?P<dotted>[\w-]+)"
    r"|\s*\[\s*(?P<quote>['\"])(?P<indexed>[^'\"]*)(?P=quote)\s*\])?"
)
USES_LINE = re.compile(r"^\s*(?:-\s+)?uses:\s*(?P<ref>\S+)(?P<rest>.*)$")
VERSION_COMMENT = re.compile(r"^\s+#\s+v\d+\.\d+\.\d+\s*$")


def load(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def steps_of(job: dict) -> list[dict]:
    return job.get("steps") or []


def expressions_in(node) -> list[str]:
    """The text of every expression in a parsed workflow node: each ${{ }} of
    its strings, mapping keys included, and each if: written without one."""
    if isinstance(node, str):
        return EXPRESSION.findall(node)
    if isinstance(node, list):
        return [found for item in node for found in expressions_in(item)]
    if isinstance(node, dict):
        found = []
        for key, value in node.items():
            found.extend(expressions_in(key))
            if key == "if" and isinstance(value, str) and "${{" not in value:
                found.append(value)
            else:
                found.extend(expressions_in(value))
        return found
    return []


def context_reads(node, context: str) -> list[str]:
    """What the expressions in a parsed workflow node read from a context, in
    order: each property's name, or "*" for the whole context or a name that is
    computed, such as toJSON(secrets) or secrets[format(...)]."""
    pattern = re.compile(CONTEXT_READ.format(context=context), re.IGNORECASE)
    return [
        match["dotted"] or match["indexed"] or "*"
        for expression in expressions_in(node)
        for match in pattern.finditer(expression)
    ]


def token_reads(node) -> list[str]:
    """The reads of the job's GITHUB_TOKEN that a node names: github.token,
    the github context as a whole, or secrets.GITHUB_TOKEN."""
    from_github = [
        name for name in context_reads(node, "github") if name in ("token", "*")
    ]
    from_secrets = [
        name
        for name in context_reads(node, "secrets")
        if name.upper() == "GITHUB_TOKEN"
    ]
    return from_github + from_secrets


@pytest.mark.parametrize(
    ("node", "reads"),
    [
        pytest.param("${{ secrets.A_KEY }}", ["A_KEY"], id="a property"),
        pytest.param("${{ secrets['A_KEY'] }}", ["A_KEY"], id="an index"),
        pytest.param('${{ secrets["A_KEY"] }}', ["A_KEY"], id="a double-quoted index"),
        pytest.param("${{ Secrets . A_KEY }}", ["A_KEY"], id="capitals and spaces"),
        pytest.param("${{ toJSON(secrets) }}", ["*"], id="the whole context"),
        pytest.param(
            "${{ secrets[format('{0}', 'A_KEY')] }}", ["*"], id="a computed name"
        ),
        pytest.param(
            "a ${{ secrets.A }} b ${{\n  secrets.B }}", ["A", "B"], id="two expressions"
        ),
        pytest.param({"env": {"K": "${{ secrets.A }}"}}, ["A"], id="a nested value"),
        pytest.param({"${{ secrets.A }}": "v"}, ["A"], id="a key"),
        pytest.param({"if": "secrets.A != ''"}, ["A"], id="an if without ${{ }}"),
        pytest.param("echo secrets.A", [], id="text outside an expression"),
        pytest.param(
            "${{ steps.secrets.outputs.a || env.secrets_note }}",
            [],
            id="another context's property of that name",
        ),
    ],
)
def test_context_reads_finds_every_form_of_a_read(node, reads):
    assert context_reads(node, "secrets") == reads


@pytest.mark.parametrize(
    ("node", "reads"),
    [
        pytest.param("${{ github.token }}", ["token"], id="github.token"),
        pytest.param("${{ toJSON(github) }}", ["*"], id="the whole github context"),
        pytest.param(
            "${{ secrets.GITHUB_TOKEN }}", ["GITHUB_TOKEN"], id="secrets.GITHUB_TOKEN"
        ),
        pytest.param("${{ github.event.pull_request.head.sha }}", [], id="an event"),
    ],
)
def test_token_reads_finds_the_job_token(node, reads):
    assert token_reads(node) == reads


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


def code_of(text: str) -> str:
    """The lines of a shell script that are not comments."""
    lines = text.splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#"))


def scripts_that_run_python() -> set[str]:
    """The paths of the scripts in .github/scripts that need the packages'
    Python: each Python script, and each shell script that runs one, itself or
    through another shell script. The scripts call each other by their path
    from the repository root."""
    scripts = WORKFLOWS.parent / "scripts"
    found = {f".github/scripts/{path.name}" for path in scripts.glob("*.py")}
    shell = {
        f".github/scripts/{path.name}": code_of(path.read_text())
        for path in scripts.glob("*.sh")
    }
    grown = True
    while grown:
        grown = False
        for name, code in shell.items():
            if name not in found and any(script in code for script in found):
                found.add(name)
                grown = True
    return found


def steps_that_run_python() -> list[tuple[str, str, dict, int]]:
    """Each step of every workflow whose run: starts a script of
    scripts_that_run_python(): (workflow file name, job id, job, step index)."""
    scripts = scripts_that_run_python()
    return [
        (workflow, job_id, job, index)
        for workflow, job_id, job in all_jobs()
        for index, step in enumerate(steps_of(job))
        if any(script in code_of(step.get("run", "")) for script in scripts)
    ]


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
    assert isinstance(job["permissions"], dict), (
        f"{workflow}: {job_id}: {job['permissions']!r}"
    )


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
        assert SHA_PIN.match(ref), (
            f"{path.name}: {ref} is not pinned to a full commit SHA"
        )
        assert VERSION_COMMENT.match(match["rest"]), (
            f"{path.name}: {ref} has no '# vX.Y.Z' comment on its line"
        )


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
            assert step.get("with", {}).get("persist-credentials") is False, (
                f"{path.name}: a checkout in {job_id} does not set persist-credentials: false"
            )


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
        assert set(jobs["ci"]["needs"]) == set(jobs) - {"ci", "notify"}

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

        assert conditional == pull_request_jobs, (
            "ci-aggregate.sh fails a skipped job that is not in PULL_REQUEST_JOBS"
        )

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

    @pytest.mark.parametrize(
        ("status", "runs"),
        [
            pytest.param("failure", True, id="only the gate failed"),
            # A pull request's newer commit cancels its older run.
            pytest.param("cancelled", False, id="never after a cancel"),
        ],
    )
    def test_the_e2e_checks_after_the_gate_still_run_when_only_the_gate_failed(
        self, jobs, status, runs
    ):
        """A blocking finding fails the job, but the E2E still reports."""
        steps = steps_of(jobs["e2e-tests"])
        (index,) = [
            i for i, step in enumerate(steps) if "image_gate.py" in step.get("run", "")
        ]
        context = {
            "github": {"event_name": "push"},
            "job": {"status": status},
            "steps": {
                "gate": {"outcome": "failure"},
                "suite_requirements": {"outcome": "success"},
            },
        }

        assert steps[index]["id"] == "gate"
        assert steps[index + 1 :]
        for step in steps[index + 1 :]:
            # A status function, so the runner adds no success() of its own.
            assert "!cancelled()" in step.get("if", ""), step
            assert bool(evaluate(step["if"], context)) is runs, step


@pytest.mark.parametrize("package", ["opal-common", "opal-client", "opal-server"])
def test_every_package_requires_the_python_ci_runs(package):
    setup_py = (PACKAGES / package / "setup.py").read_text()

    assert f"python_requires={PACKAGES_PYTHON_REQUIRES}," in setup_py
    assert f'"Programming Language :: Python :: {PACKAGES_PYTHON}",' in setup_py


def test_finds_the_jobs_that_run_a_workflow_script():
    jobs = {(workflow, job_id) for workflow, job_id, _, _ in steps_that_run_python()}

    assert ".github/scripts/security-scan.sh" in scripts_that_run_python()
    assert ".github/scripts/digest.sh" in scripts_that_run_python()
    assert jobs >= {
        ("security.yml", "security-scan"),
        ("security.yml", "digest"),
        ("on_release.yml", "test-images"),
        ("on_release.yml", "verify"),
        ("rebuild_images.yml", "test"),
        ("rebuild_images.yml", "verify"),
        ("tests.yml", "build"),
        ("tests.yml", "e2e-tests"),
        ("mutation.yml", "mutation"),
    }


@pytest.mark.parametrize(
    ("workflow", "job_id", "job", "index"),
    steps_that_run_python(),
    ids=[
        f"{name}:{job_id}:{index}" for name, job_id, _, index in steps_that_run_python()
    ],
)
def test_a_workflow_script_runs_on_the_packages_python(workflow, job_id, job, index):
    """The scripts are written for 3.14, ruff's target-version, which formats
    them with syntax that older Pythons cannot parse. The runner's own python3
    is older, so the job sets up 3.14 before the step, with no condition that
    could skip it."""
    setups = [
        step
        for step in steps_of(job)[:index]
        if step.get("uses", "").startswith("actions/setup-python@") and "if" not in step
    ]

    assert setups, (
        f"{workflow}: {job_id} runs a workflow script before it sets up Python"
    )
    versions = [str(setups[-1].get("with", {}).get("python-version"))]
    if versions == ["${{ matrix.python-version }}"]:
        versions = [str(leg) for leg in job["strategy"]["matrix"]["python-version"]]
    assert versions, (workflow, job_id)
    for version in versions:
        assert version in (PACKAGES_PYTHON, f"{PACKAGES_PYTHON}.x"), (workflow, job_id)


class TestTests:
    """tests.yml: the Python of the unit and E2E jobs, and the unit job's
    check of what the packages would publish."""

    @pytest.fixture
    def jobs(self):
        return load(WORKFLOWS / "tests.yml")["jobs"]

    def test_the_unit_job_runs_on_the_packages_python_only(self, jobs):
        assert jobs["build"]["strategy"]["matrix"] == {
            "python-version": [PACKAGES_PYTHON]
        }

    def test_the_e2e_job_runs_on_the_packages_python(self, jobs):
        assert setup_python_versions(jobs["e2e-tests"]) == [PACKAGES_PYTHON]

    def test_the_unit_job_checks_what_the_packages_would_publish(self, jobs):
        """The release refuses a wheel or an sdist that carries a test module,
        a conftest.py or a key (check_dist.py), and its dry run starts only on
        a packaging change. The unit job builds the same dists from the
        committed files, with the release's hashed tools, and runs the same
        check, so the pull request that adds such a file fails, not the
        release."""
        release = load(WORKFLOWS / "on_release.yml")["jobs"]["build-packages"]
        packages = "for package in opal-common opal-client opal-server; do"
        (step,) = [
            step
            for step in steps_of(jobs["build"])
            if ".github/scripts/check_dist.py" in step.get("run", "")
        ]
        code = code_of(step["run"]).replace("\\\n", " ")

        assert any(packages in step.get("run", "") for step in steps_of(release))
        assert packages in code
        assert "git archive HEAD packages README.md" in code
        assert (
            "install --quiet --require-hashes --only-binary :all: "
            "-r ci/release-build/requirements.txt"
        ) in " ".join(code.split())
        assert "setup.py -q sdist" in code
        assert "bdist_wheel" in code


class TestE2e:
    """tests.yml: the E2E job runs the pytest suite in app-tests on the stack's
    own git server, with no secret. One step names the job's token, which the
    job's permissions keep to reading the repository; the actions read it too,
    through their inputs' defaults."""

    TOKEN_READERS = ["Check the server image's SSH known_hosts and home"]

    @pytest.fixture
    def job(self):
        return load(WORKFLOWS / "tests.yml")["jobs"]["e2e-tests"]

    def test_installs_the_suite_from_its_hashed_requirements(self, job):
        assert any(
            "pip install --require-hashes -r app-tests/requirements.txt"
            in step.get("run", "")
            for step in steps_of(job)
        )

    def test_runs_the_whole_suite_on_the_images_it_built(self, job):
        (suite,) = [
            step
            for step in steps_of(job)
            if step.get("run", "").strip() == "python -m pytest"
        ]

        assert suite["working-directory"] == "app-tests"
        assert suite["env"] == {"OPAL_IMAGE_TAG": "test"}
        # It runs on every event, and after a failed image gate, but never after a cancel.
        assert suite["if"] == (
            "${{ !cancelled() && (success() || steps.gate.outcome == 'failure') }}"
        )

    def test_no_step_sees_a_secret(self, job):
        assert [
            name
            for name in context_reads(job, "secrets")
            if name.upper() != "GITHUB_TOKEN"
        ] == []

    def test_only_the_known_hosts_check_names_the_read_only_token(self, job):
        readers = [step.get("name") for step in steps_of(job) if token_reads(step)]
        outside_the_steps = {key: value for key, value in job.items() if key != "steps"}

        assert readers == self.TOKEN_READERS
        assert token_reads(outside_the_steps) == []
        assert job["permissions"] == {"contents": "read"}


class TestE2eGithub:
    """e2e-github.yml: the E2E suite's policy repo tests with the repo on
    github.com over SSH, where the deploy key's secret is set, outside the
    required checks."""

    WORKFLOW = "e2e-github.yml"
    DEPLOY_KEY = "${{ secrets.OPAL_TESTS_POLICY_REPO_DEPLOY_KEY }}"

    @pytest.fixture
    def jobs(self):
        return load(WORKFLOWS / self.WORKFLOW)["jobs"]

    def test_is_not_a_required_check(self, jobs):
        assert self.WORKFLOW not in REQUIRED_CHECKS
        assert not set(jobs) & set(load(WORKFLOWS / "tests.yml")["jobs"])

    def test_runs_weekly_so_the_deploy_key_stays_in_use(self):
        triggers = load(WORKFLOWS / self.WORKFLOW)[True]

        assert set(triggers) == {
            "push",
            "pull_request",
            "workflow_dispatch",
            "schedule",
        }
        (entry,) = triggers["schedule"]
        minute, hour, day_of_month, month, day_of_week = entry["cron"].split()
        assert (day_of_month, month) == ("*", "*")
        assert day_of_week.isdigit() and minute.isdigit() and hour.isdigit()

    def test_runs_only_when_the_deploy_key_is_set(self, jobs):
        (check,) = steps_of(jobs["deploy-key"])
        lane = jobs["e2e-github-ssh"]

        assert check["env"] == {"DEPLOY_KEY": self.DEPLOY_KEY}
        assert jobs["deploy-key"]["outputs"] == {
            "present": "${{ steps.check.outputs.present }}"
        }
        assert lane["needs"] == "deploy-key"
        assert lane["if"] == "needs.deploy-key.outputs.present == 'true'"

    def run_key_check(self, throwaway_repo, deploy_key: str) -> tuple[str, str, str]:
        """Run the deploy-key job's step as the runner does, with DEPLOY_KEY
        set to deploy_key: (its stdout, its outputs file, its job summary)."""
        workflow = load(WORKFLOWS / self.WORKFLOW)
        (check,) = steps_of(workflow["jobs"]["deploy-key"])
        throwaway_repo.write("step.sh", check["run"])
        shell = workflow["defaults"]["run"]["shell"].replace("{0}", "step.sh")
        throwaway_repo.write(
            "run-step.sh", f"#!/usr/bin/env bash\nexec {shell}\n", executable=True
        )
        outputs = throwaway_repo.write("outputs", "")
        summary = throwaway_repo.write("summary", "")

        result = throwaway_repo.run(
            "run-step.sh",
            env={
                "DEPLOY_KEY": deploy_key,
                "GITHUB_OUTPUT": str(outputs),
                "GITHUB_STEP_SUMMARY": str(summary),
            },
        )

        assert result.returncode == 0, result.output
        return result.stdout, outputs.read_text(), summary.read_text()

    def test_says_why_the_lane_skipped_when_the_key_is_not_in_the_run(
        self, throwaway_repo
    ):
        """A Dependabot or fork pull request runs without the secret: the run
        says so in a notice and in the job summary, not only in a skipped job."""
        stdout, outputs, summary = self.run_key_check(throwaway_repo, "")

        assert outputs == "present=false\n"
        (notice,) = [
            line for line in stdout.splitlines() if line.startswith("::notice")
        ]
        assert "OPAL_TESTS_POLICY_REPO_DEPLOY_KEY" in notice
        assert "OPAL_TESTS_POLICY_REPO_DEPLOY_KEY" in summary
        assert "skipped" in summary

    def test_runs_the_lane_quietly_when_the_key_is_in_the_run(self, throwaway_repo):
        stdout, outputs, summary = self.run_key_check(throwaway_repo, "a deploy key")

        assert outputs == "present=true\n"
        assert stdout == ""
        assert summary == ""

    def test_runs_the_policy_repo_tests_on_the_images_it_built(self, jobs):
        steps = steps_of(jobs["e2e-github-ssh"])
        builds = {
            step["with"]["target"]: step["with"]["tags"].strip()
            for step in steps
            if step.get("uses", "").startswith("docker/build-push-action@")
        }
        (suite,) = [
            step for step in steps if step.get("run", "").startswith("python -m pytest")
        ]

        assert builds == {
            "client": "permitio/opal-client:test",
            "server": "permitio/opal-server:test",
        }
        assert suite["run"].strip() == (
            "python -m pytest --policy-repo=github -m policy_repo"
        )
        assert suite["working-directory"] == "app-tests"
        assert suite["env"] == {
            "OPAL_IMAGE_TAG": "test",
            "OPAL_TESTS_POLICY_REPO_DEPLOY_KEY": self.DEPLOY_KEY,
        }

    def test_only_the_key_check_and_the_tests_see_the_key(self, jobs):
        workflow = load(WORKFLOWS / self.WORKFLOW)
        readers = [
            (job_id, step.get("id", step.get("name")))
            for job_id, job in jobs.items()
            for step in steps_of(job)
            if context_reads(step, "secrets")
        ]
        read_by_the_steps = [
            name
            for job in jobs.values()
            for step in steps_of(job)
            for name in context_reads(step, "secrets")
        ]

        assert all("env" not in job for job in jobs.values())
        assert readers == [
            ("deploy-key", "check"),
            ("e2e-github-ssh", "E2E tests, policy repo on GitHub over SSH"),
        ]
        assert set(read_by_the_steps) == {"OPAL_TESTS_POLICY_REPO_DEPLOY_KEY"}
        # No job-level or workflow-level key reads a secret.
        assert context_reads(workflow, "secrets") == read_by_the_steps


class TestGitCliInImage:
    """tests.yml: the git command-line tests run in the server image, under its
    sh, git and ssh."""

    TESTS = PACKAGES / "opal-server" / "opal_server" / "tests"
    DOCKERFILE = WORKFLOWS.parents[1] / "docker" / "Dockerfile"

    @pytest.fixture
    def job(self):
        return load(WORKFLOWS / "tests.yml")["jobs"]["git-cli-in-image"]

    @pytest.fixture
    def command(self, job):
        (run,) = [
            step["run"] for step in steps_of(job) if "docker run" in step.get("run", "")
        ]
        return run.split()

    def test_builds_the_server_test_target(self, job):
        (build,) = [
            step["with"]
            for step in steps_of(job)
            if step.get("uses", "").startswith("docker/build-push-action@")
        ]

        assert build["target"] == "server-test"
        assert build["push"] is False
        assert build["load"] is True

    def test_runs_the_tests_from_the_checkout_offline_with_sshd_required(self, command):
        assert command[:4] == ["docker", "run", "--rm", "--init"]
        # As the image's user, not root, for whom the permission tests skip themselves.
        assert "--user 1000:1000" in " ".join(command)
        assert "--network none" in " ".join(command)
        assert "TESTS_REQUIRE_SSHD=1" in command
        assert '"$PWD:/src:ro"' in command

    def test_a_build_with_no_target_is_still_the_server_image(self):
        """Docker builds the last stage when it gets no --target, and server-
        test comes after the server stage it builds on."""
        lines = [line.strip() for line in self.DOCKERFILE.read_text().splitlines()]
        last = max(i for i, line in enumerate(lines) if line.startswith("FROM "))

        assert lines[last] == "FROM server"
        assert all(not line or line.startswith("#") for line in lines[last + 1 :])

    def test_installs_pytest_from_hashed_requirements(self):
        assert (
            "pip install --no-cache-dir --require-hashes -r /tmp/server-test-requirements.txt"
            in self.DOCKERFILE.read_text()
        )

    def test_runs_every_git_cli_test_file(self, command):
        files = {Path(arg).name for arg in command if arg.endswith("_test.py")}
        git_cli = {path.name for path in self.TESTS.glob("git_cli*_test.py")}

        assert git_cli, "no git_cli*_test.py under opal_server/tests"
        assert git_cli <= files
        assert {
            "git_config_isolation_test.py",
            "git_repack_test.py",
            "scope_git_fetch_settings_test.py",
            "scopes_git_backend_removed_test.py",
            "git_host_keys_test.py",
            "scope_clone_size_limit_test.py",
        } <= files
        for name in files:
            assert (self.TESTS / name).is_file(), name


class TestImageLock:
    """The images install their Python packages from the hashed lock
    docker/lock/requirements.txt, which one Dependabot entry updates."""

    ROOT = WORKFLOWS.parents[1]
    DOCKERFILE = ROOT / "docker" / "Dockerfile"

    @pytest.fixture
    def code(self):
        """The lines of docker/Dockerfile that are not comments."""
        lines = self.DOCKERFILE.read_text().splitlines()
        return [line.strip() for line in lines if not line.lstrip().startswith("#")]

    def test_pip_installs_the_lock_the_test_requirements_and_no_package_dependency(
        self, code
    ):
        installs = [re.search(r"pip install [^&]*", line) for line in code]
        package = "pip install --no-cache-dir --no-deps --no-build-isolation ."

        assert [m.group().strip() for m in installs if m] == [
            "pip install --no-cache-dir --require-hashes --no-deps --only-binary :all:"
            " -r ./requirements.txt",
            package,
            package,
            package,
            "pip install --no-cache-dir --require-hashes -r /tmp/server-test-requirements.txt",
        ]
        assert "COPY docker/lock/requirements.txt ./requirements.txt" in code

    def test_pip_check_follows_every_opal_package_install(self, code):
        package = "pip install --no-cache-dir --no-deps --no-build-isolation . && \\"
        starts = [i for i, line in enumerate(code) if line == package]

        assert len(starts) == 3
        for i in starts:
            assert code[i + 1 : i + 3] == [
                "rm -rf build ./*.egg-info && \\",
                "pip check",
            ]


def test_the_image_check_finds_tests_certificates_keys_and_env_files(tmp_path):
    """The E2E job's check that the images carry none of the packages'
    tests, certificates, keys or environment files, run on a made-up image:
    its find command, with /opal/packages and /opt/venv under tmp_path."""
    (step,) = [
        step
        for step in steps_of(load(WORKFLOWS / "tests.yml")["jobs"]["e2e-tests"])
        if step.get("name") == "Check that the packages' tests are not in the images"
    ]
    (command,) = re.findall(
        r"""found=\$\(docker run --rm --entrypoint sh "\$image" -c '([^']+)'\)""",
        step["run"],
    )
    site_packages = "opt/venv/lib/python3.14/site-packages"
    expected = [
        "opal/packages/opal-common/opal_common/tests/config_test.py",
        "opal/packages/opal-common/x.pem",
        "opal/packages/opal-server/.env",
        "opal/packages/opal-server/.env.local",
        "opal/packages/opal-client/x.key",
        "opal/packages/opal-client/x.p12",
        "opal/packages/opal-client/x.pfx",
        f"{site_packages}/opal_server/tests",
        f"{site_packages}/opal_common/x.pem",
        f"{site_packages}/opal_common/.env",
        f"{site_packages}/opal_common/x.key",
        f"{site_packages}/opal_common/x.p12",
        f"{site_packages}/opal_common/x.pfx",
    ]
    # Modules, and a package that is not OPAL's (certifi ships its CA bundle as cacert.pem).
    not_expected = [
        "opal/packages/opal-common/opal_common/config.py",
        f"{site_packages}/opal_common/config.py",
        f"{site_packages}/certifi/cacert.pem",
    ]
    for relative in expected + not_expected:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if relative.endswith("/tests"):
            path.mkdir()
        else:
            path.write_text("")
    script = command.replace("/opal/packages", f"{tmp_path}/opal/packages").replace(
        "/opt/venv", f"{tmp_path}/opt/venv"
    )

    completed = subprocess.run(
        ["sh", "-c", script], capture_output=True, text=True, timeout=30, check=True
    )

    assert sorted(completed.stdout.split()) == sorted(
        str(tmp_path / p) for p in expected
    )


class TestUvLocks:
    """Each lock that uv pip compile writes has one Dependabot entry, of the uv
    ecosystem, and a pip-compile hook that compiles it again with the command
    its header records."""

    ROOT = WORKFLOWS.parents[1]
    HEADER = "# This file was autogenerated by uv via the following command:"
    LOCKS = {
        "docker/lock/requirements.txt",
        "docker/server-test/requirements.txt",
        "app-tests/requirements.txt",
        "app-tests/git-leak/requirements.txt",
        "ci/script-tests/requirements.txt",
        "ci/release-build/requirements.txt",
        "ci/dev/requirements.txt",
    }

    @pytest.fixture
    def locks(self):
        """The locks in the checkout, as paths from the repository root."""
        found = set()
        skipped = ("node_modules", "venv", "bin")
        for top, dirs, files in os.walk(self.ROOT):
            hidden = [d for d in dirs if d.startswith((".", "_")) and d != ".github"]
            dirs[:] = [d for d in dirs if d not in skipped and d not in hidden]
            for name in files:
                path = Path(top) / name
                if name.endswith(".txt"):
                    with path.open(errors="replace") as file:
                        if file.readline().rstrip("\n") == self.HEADER:
                            found.add(path.relative_to(self.ROOT).as_posix())
        return found

    @pytest.fixture
    def updates(self):
        return load(self.ROOT / ".github" / "dependabot.yml")["updates"]

    def included(self, lock: str) -> list[str]:
        """The requirements files that a lock's requirements.in includes with
        -r, as paths from the repository root."""
        source = self.ROOT / (lock.removesuffix(".txt") + ".in")
        return [
            Path(os.path.normpath(source.parent / line.split(maxsplit=1)[1]))
            .relative_to(self.ROOT)
            .as_posix()
            for line in source.read_text().splitlines()
            if line.startswith("-r ")
        ]

    def test_finds_every_lock(self, locks):
        assert locks == self.LOCKS

    def test_one_dependabot_entry_owns_each_lock_and_it_is_uv(self, updates):
        """Dependabot's pip and uv fetchers read a directory and its immediate
        subdirectories; exclude-paths drops what it matches."""
        for lock in self.LOCKS:
            lock_dir = str(Path(lock).parent)
            owners = []
            for update in updates:
                if update["package-ecosystem"] not in ("pip", "uv"):
                    continue
                excluded = any(
                    fnmatch(lock, p) for p in update.get("exclude-paths", [])
                )
                for directory in update.get("directories", [update.get("directory")]):
                    directory = directory.strip("/") or "."
                    reached = directory in (lock_dir, str(Path(lock_dir).parent))
                    if reached and not excluded:
                        owners.append((update["package-ecosystem"], directory))

            assert [ecosystem for ecosystem, _ in owners] == ["uv"], (lock, owners)

    def test_the_locks_of_the_packages_ranges_move_only_inside_them(self, updates):
        """The images' lock and the unit tests' lock are compiled from the
        published packages' requirements files. Those ranges belong to the pip
        entry: an entry of the lock that edits requirements, as increase does,
        would raise their floors."""
        compiled_from_ranges = sorted(
            str(Path(lock).parent)
            for lock in self.LOCKS
            if "packages/requirements.txt" in self.included(lock)
        )

        assert compiled_from_ranges == ["ci/dev", "docker/lock"]
        for directory in compiled_from_ranges:
            (entry,) = [u for u in updates if entry_directories(u) == [directory]]
            assert entry["versioning-strategy"] == "lockfile-only", directory

    def test_a_hook_compiles_each_lock_with_its_header_command(self):
        """The hook runs when the lock, its requirements.in or a file that one
        includes changes."""
        config = load(self.ROOT / ".pre-commit-config.yaml")
        hooks = [
            hook
            for repo in config["repos"]
            for hook in repo["hooks"]
            if hook["id"] == "pip-compile"
        ]
        for lock in self.LOCKS:
            source = lock.removesuffix(".txt") + ".in"
            (hook,) = [h for h in hooks if re.search(h["files"], lock)]
            command = (self.ROOT / lock).read_text().splitlines()[1]

            for path in [source, *self.included(lock)]:
                assert re.search(hook["files"], path), (lock, path)
            assert command == "#    uv pip compile " + " ".join(hook["args"]), lock

    def test_the_workflow_scripts_tests_run_on_the_packages_python(self):
        job = load(WORKFLOWS / "pre-commit.yml")["jobs"]["pre-commit"]
        (versions,) = setup_python_versions(job)
        (tests,) = [
            step["run"] for step in steps_of(job) if "pytest" in step.get("run", "")
        ]

        assert versions.split()[-1] == f"{PACKAGES_PYTHON}.x"
        assert f'--python {PACKAGES_PYTHON} "$venv"' in tests


def test_expected_hooks_counts_the_hooks_that_run_on_every_file():
    """prek-count.sh fails the pre-commit job when another number of hooks
    than EXPECTED_HOOKS reports. `prek run --all-files` runs the hooks of the
    pre-commit stage, which leaves out the commit-msg one."""
    config = load(ROOT / ".pre-commit-config.yaml")
    hooks = [
        hook["id"]
        for repo in config["repos"]
        for hook in repo["hooks"]
        if "pre-commit" in hook.get("stages", config["default_stages"])
    ]

    expected = load(WORKFLOWS / "pre-commit.yml")["env"]["EXPECTED_HOOKS"]
    assert int(expected) == len(hooks)


class TestRedisMajors:
    """The Redis broadcaster turns redis-py's retries off in the API of
    redis-py 6 and later, so nothing holds a redis major back any more:
    Dependabot proposes redis updates, majors included, for opal-server's
    range and for the locks compiled from it (the images' lock and the unit
    tests' lock), as for any other package. An ignore of redis, of any update
    type, would leave the range on a line that gets no more fixes."""

    @pytest.fixture
    def updates(self):
        return load(ROOT / ".github" / "dependabot.yml")["updates"]

    def test_dependabot_updates_the_redis_range_and_its_locks(self, updates):
        ranges = [
            u for u in updates if "/packages/opal-server" in u.get("directories", [])
        ]
        locks = [
            u for u in updates if u.get("directory") in ("/docker/lock", "/ci/dev")
        ]

        assert (len(ranges), len(locks)) == (1, 2)

    def test_dependabot_holds_back_no_redis_update(self, updates):
        held_back = [
            (entry["package-ecosystem"], ignore)
            for entry in updates
            for ignore in entry.get("ignore", [])
            if fnmatchcase("redis", ignore["dependency-name"].lower())
        ]

        assert held_back == []


def test_only_the_actions_entry_of_dependabot_reads_under_github():
    """GitHub refuses a Dependabot pull request that changes a file under
    .github/ unless it updates GitHub Actions (dependabot/dependabot-core#15721):
    the update fails with dependency_file_not_supported. So the files that every
    other entry updates live outside .github."""
    updates = load(ROOT / ".github" / "dependabot.yml")["updates"]
    under_github = [
        (update["package-ecosystem"], directory)
        for update in updates
        if update["package-ecosystem"] != "github-actions"
        for directory in update.get("directories", [update.get("directory")])
        if Path(directory.strip("/")).parts[:1] == (".github",)
    ]

    assert under_github == []


def dependabot_updates() -> list[dict]:
    return load(ROOT / ".github" / "dependabot.yml")["updates"]


def entry_directories(update: dict) -> list[str]:
    """An entry's directories, as paths from the repository root."""
    found = update.get("directories", [update.get("directory")])
    return [directory.strip("/") or "." for directory in found]


def group_of(update: dict, package: str, level: str) -> str | None:
    """The group of an entry whose pull request takes a version update of a
    package, or None when the update gets a pull request of its own.

    Dependabot puts an update in the first group, in the file's order, whose
    patterns match the package's name and whose update types hold the update's
    level.

    Args:
        update: The entry of dependabot.yml.
        package: The dependency's name.
        level: major, minor or patch.
    """
    for name, group in (update.get("groups") or {}).items():
        if group.get("applies-to", "version-updates") != "version-updates":
            continue
        if level not in group.get("update-types", ["major", "minor", "patch"]):
            continue
        excluded = group.get("exclude-patterns", [])
        if any(fnmatchcase(package, pattern) for pattern in excluded):
            continue
        if any(fnmatchcase(package, pattern) for pattern in group.get("patterns", [])):
            return name
    return None


def test_every_dependabot_entry_runs_weekly_with_a_cooldown_and_a_limit():
    """What the header of dependabot.yml says of every entry."""
    for update in dependabot_updates():
        where = (update["package-ecosystem"], entry_directories(update))

        assert update["schedule"] == {"interval": "weekly", "day": "monday"}, where
        assert update["cooldown"]["default-days"] == 7, where
        assert update["open-pull-requests-limit"] == 5, where


@pytest.mark.parametrize("level", ["minor", "patch"])
def test_every_dependabot_entry_groups_minor_and_patch_updates(level):
    """A minor or patch update of any dependency lands in a grouped pull
    request, so a week's updates of one entry come as one pull request."""
    ungrouped = [
        (update["package-ecosystem"], entry_directories(update))
        for update in dependabot_updates()
        if group_of(update, "any-dependency", level) is None
    ]

    assert ungrouped == []


def test_no_dependabot_group_takes_the_majors_of_two_packages():
    """A major update can break what uses the package, so it arrives alone,
    where a failure points at it."""
    shared = [
        (update["package-ecosystem"], name, group.get("patterns"))
        for update in dependabot_updates()
        for name, group in (update.get("groups") or {}).items()
        if group.get("applies-to", "version-updates") == "version-updates"
        and "major" in group.get("update-types", ["major", "minor", "patch"])
        and (len(group.get("patterns", [])) != 1 or "*" in group["patterns"][0])
    ]

    assert shared == []


class TestDependabotPipGroups:
    """The groups of the pip entry, which reads the packages' ranges and the
    root requirements.txt."""

    @pytest.fixture
    def entry(self):
        (entry,) = [u for u in dependabot_updates() if u["package-ecosystem"] == "pip"]
        return entry

    @pytest.mark.parametrize(
        ("package", "level", "group"),
        [
            # The test tools of the root requirements.txt come apart from the packages'
            # ranges. A major of one of them arrives alone.
            ("pytest", "minor", "tooling"),
            ("pytest-asyncio", "patch", "tooling"),
            ("pytest-rerunfailures", "minor", "tooling"),
            ("pytest-timeout", "patch", "tooling"),
            ("pytest", "major", None),
            ("fastapi", "minor", "minor-and-patch"),
            ("fastapi", "major", None),
            # Declared in more than one directory: one group each, so a major moves the
            # directories together and still arrives alone.
            ("aiohttp", "major", "aiohttp-major"),
            ("click", "major", "click-major"),
            ("gitpython", "major", "gitpython-major"),
            ("pyjwt", "major", "pyjwt-major"),
            ("tenacity", "major", "tenacity-major"),
        ],
    )
    def test_an_update_lands_in_its_group(self, entry, package, level, group):
        assert group_of(entry, package, level) == group


class TestDependabotCompose:
    """Dependabot moves the images that the compose files pin by tag and
    digest, as it moves the FROM lines of the Dockerfiles: a pin that nothing
    moves keeps every vulnerability found after it was set."""

    # Dependabot's compose fetcher reads the files of an entry's directory whose names match this
    # pattern, found anywhere in the name, in any case: FILENAME_REGEX in
    # docker/lib/dependabot/docker_compose/file_fetcher.rb of dependabot/dependabot-core.
    NAME = re.compile(
        r"(docker-)?compose(-\w+)?(?>\.[\w-]+)?\.ya?ml", re.IGNORECASE | re.ASCII
    )

    def entries(self) -> list[dict]:
        return [
            u
            for u in dependabot_updates()
            if u["package-ecosystem"] == "docker-compose"
        ]

    def read_by_dependabot(self) -> set[str]:
        """The files that the docker-compose entries read, as paths from the
        repository root."""
        return {
            (Path(directory) / path.name).as_posix()
            for update in self.entries()
            for directory in entry_directories(update)
            for path in (ROOT / directory).iterdir()
            if path.is_file() and self.NAME.search(path.name)
        }

    @staticmethod
    def pinned_by_digest() -> set[str]:
        """The tracked compose files with an image pinned by digest."""
        listed = subprocess.run(
            [
                "git",
                "-C",
                str(ROOT),
                "ls-files",
                "-z",
                "*compose*.yml",
                "*compose*.yaml",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        found = set()
        for relative in filter(None, listed.stdout.split("\0")):
            services = load(ROOT / relative).get("services") or {}
            images = [spec.get("image") or "" for spec in services.values()]
            if any("@sha256:" in image for image in images):
                found.add(relative)
        return found

    @pytest.mark.parametrize(
        ("name", "read"),
        [
            ("docker-compose.yml", True),
            ("docker-compose-example.yml", True),
            ("docker-compose-github.yml", True),
            ("compose.yaml", True),
            ("docker-compose.override.yml", True),
            ("docker-compose-app-tests.yml", False),
            ("docker-compose-with-security.yml", False),
            ("compose.json", False),
        ],
    )
    def test_the_name_pattern_is_dependabots(self, name, read):
        assert bool(self.NAME.search(name)) is read

    def test_one_entry_reads_the_compose_files_ci_runs(self):
        assert [sorted(entry_directories(u)) for u in self.entries()] == [
            ["app-tests", "app-tests/git-leak", "docker"]
        ]

    def test_each_directory_of_the_entry_holds_a_file_dependabot_reads(self):
        directories = [d for u in self.entries() for d in entry_directories(u)]
        read = self.read_by_dependabot()

        assert directories
        assert [
            d for d in directories if not any(Path(f).parent == Path(d) for f in read)
        ] == []

    def test_every_image_pinned_by_digest_is_in_a_file_dependabot_reads(self):
        pinned = self.pinned_by_digest()

        assert pinned
        assert sorted(pinned - self.read_by_dependabot()) == []


class TestE2eScopes:
    """tests.yml: the scope bed runs once, with its base compose file alone:
    scope sources are fetched with git only."""

    BED = WORKFLOWS.parents[1] / "app-tests" / "git-leak"

    @pytest.fixture
    def job(self):
        return load(WORKFLOWS / "tests.yml")["jobs"]["e2e-scopes"]

    @pytest.fixture
    def run(self, job):
        (step,) = [
            step
            for step in steps_of(job)
            if step.get("run", "").startswith("python -m pytest")
        ]
        return step

    def test_runs_once(self, job):
        assert "strategy" not in job
        assert job["name"] == "Scope E2E"

    def test_runs_the_base_compose_file_alone(self, run):
        assert run["working-directory"] == "app-tests/git-leak"
        assert run["env"]["COMPOSE_FILE"] == "docker-compose.yml"
        assert sorted(p.name for p in self.BED.glob("docker-compose*.yml")) == [
            "docker-compose.yml"
        ]

    def test_runs_the_backend_check(self, run):
        assert "test_backend.py" in run["run"].split()

    def test_installs_the_bed_from_its_hashed_requirements(self, job):
        assert any(
            "pip install --require-hashes -r app-tests/git-leak/requirements.txt"
            in step.get("run", "")
            for step in steps_of(job)
        )


# A pip install, by pip, python -m pip, a venv's "$venv/bin/pip" or uv pip, up to the end of its
# command.
PIP_INSTALL = re.compile(r"\bpip3?[\"']?\s+install\b[^\n;&|]*")

# The three packages, as the unit and mutation jobs install them: editable, with --no-deps.
EDITABLE_PACKAGES = (
    "./packages/opal-common",
    "./packages/opal-client",
    "./packages/opal-server",
)

# The pip installs of a workflow that take no hashed lock: (workflow, job id, the start of the
# command).
UNLOCKED_INSTALLS = {
    # test-packages installs the release's own wheels into a venv of its own as a user does: pip at
    # the version CI uses, then the wheels, whose dependencies pip finds on PyPI. It publishes
    # nothing.
    ("on_release.yml", "test-packages", "pip install --quiet pip==26.2.2"),
    (
        "on_release.yml",
        "test-packages",
        'pip" install "$PACKAGES"/opal-common/dist/*.whl',
    ),
    # A package the step writes, with no dependencies, installed in an image built FROM the
    # client, as the docs add a custom fetch provider.
    ("tests.yml", "e2e-tests", "pip install --user --no-build-isolation /tmp/fetcher"),
}


def requirement_lines(path: Path) -> list[str]:
    """The requirements of a requirements file, each with its continuation
    lines; comments and blank lines left out."""
    lines = path.read_text().replace("\\\n", " ").splitlines()
    return [
        line.strip()
        for line in lines
        if line.strip() and not line.lstrip().startswith("#")
    ]


def install_gap(command: str, locate) -> str | None:
    """Why a pip install takes a package from elsewhere than a hashed lock,
    or None when it does not.

    It may install requirements files (-r) with --require-hashes, each of
    whose requirements carries a sha256 hash, or the three packages,
    editable, with --no-deps. locate maps a requirements file the command
    names to its path in the checkout, or to None.
    """
    words = [word.strip("\"'") for word in command.split()]
    words = words[words.index("install") + 1 :]
    files, editables, targets = [], [], []
    index = 0
    while index < len(words):
        word = words[index]
        if word in ("-r", "--requirement"):
            files.append(words[index + 1])
            index += 2
        elif word in ("-e", "--editable"):
            editables.append(words[index + 1])
            index += 2
        elif word in ("--python", "--only-binary"):
            index += 2
        elif word.startswith("-"):
            index += 1
        else:
            targets.append(word)
            index += 1

    if targets:
        return f"installs {targets} by name or path"
    if editables:
        if files or "--no-deps" not in words:
            return (
                "installs editable packages with other packages or their dependencies"
            )
        if set(editables) - set(EDITABLE_PACKAGES):
            return (
                f"installs {sorted(set(editables) - set(EDITABLE_PACKAGES))} editable"
            )
        return None
    if not files:
        return "installs no requirements file"
    if "--require-hashes" not in words:
        return "installs without --require-hashes"
    for name in files:
        path = locate(name)
        if path is None or not path.is_file():
            return f"{name} is not a file of the checkout"
        unhashed = [
            line for line in requirement_lines(path) if "--hash=sha256:" not in line
        ]
        if unhashed:
            return f"{name} has requirements without a sha256 hash: {unhashed}"
    return None


def workflow_installs() -> list[tuple[str, str, str, Path]]:
    """Each pip install a run step of a workflow runs: (workflow, job id,
    command, the step's directory)."""
    found = []
    for workflow, job_id, job in all_jobs():
        for step in steps_of(job):
            code = code_of(step.get("run", "")).replace("\\\n", " ")
            directory = ROOT / step.get("working-directory", ".")
            for install in PIP_INSTALL.findall(code):
                found.append((workflow, job_id, " ".join(install.split()), directory))
    return found


def is_unlocked(workflow: str, job_id: str, command: str) -> bool:
    return any(
        (workflow, job_id) == (allowed_workflow, allowed_job)
        and command.startswith(start)
        for allowed_workflow, allowed_job, start in UNLOCKED_INSTALLS
    )


class TestHashedInstalls:
    """Every pip install in a workflow's run: steps takes its packages from a
    lock that records each file's sha256, so such a run installs the files the
    lock was reviewed with, never what PyPI resolves on the day (prek's installs
    of the hooks are pinned by version only): the unit and mutation jobs
    install ci/dev/requirements.txt and then the three packages without their
    dependencies, and the scope bed's seed image installs the bed's own
    lock."""

    BED = ROOT / "app-tests" / "git-leak"

    def test_every_workflow_install_takes_its_packages_from_a_hashed_lock(self):
        gaps = []
        for workflow, job_id, command, directory in workflow_installs():
            if is_unlocked(workflow, job_id, command):
                continue
            gap = install_gap(
                command, lambda name, directory=directory: directory / name
            )
            if gap:
                gaps.append(f"{workflow}: {job_id}: {command}: {gap}")

        assert gaps == []

    def test_finds_every_kind_of_install(self):
        commands = [command for _, _, command, _ in workflow_installs()]

        assert any(c.startswith("pip install --require-hashes") for c in commands)
        assert any(c.startswith("pip install --quiet --python") for c in commands)
        assert any(c.startswith('pip" install') for c in commands)

    def test_every_install_left_unlocked_is_still_there(self):
        installs = workflow_installs()

        for workflow, job_id, start in UNLOCKED_INSTALLS:
            assert any(
                (found_workflow, found_job) == (workflow, job_id)
                and command.startswith(start)
                for found_workflow, found_job, command, _ in installs
            ), (workflow, job_id, start)

    @pytest.mark.parametrize(
        ("workflow", "job_id"), [("tests.yml", "build"), ("mutation.yml", "mutation")]
    )
    def test_the_unit_and_mutation_jobs_install_the_dev_lock_then_the_packages(
        self, workflow, job_id
    ):
        editable = " ".join(f"-e {package}" for package in EDITABLE_PACKAGES)
        (step,) = [
            step["run"]
            for step in steps_of(load(WORKFLOWS / workflow)["jobs"][job_id])
            if "pip install" in step.get("run", "")
        ]
        installs = [
            " ".join(install.split())
            for install in PIP_INSTALL.findall(code_of(step).replace("\\\n", " "))
        ]

        assert installs == [
            "pip install --require-hashes -r ci/dev/requirements.txt",
            f"pip install --no-deps --no-build-isolation {editable}",
        ]
        assert code_of(step).strip().splitlines()[-1] == "pip check"

    def test_the_dev_lock_pins_the_test_tools_the_root_requirements_pin(self):
        """Dependabot's tooling group moves pytest and its plugins in the root
        requirements.txt, and nothing moves ci/dev's exact pins, which the unit
        and mutation jobs run: a tooling pull request fails here until
        ci/dev/requirements.in moves with it."""
        tool = re.compile(r"^(pytest(?:-[\w-]+)?)==([^\s#]+)", re.MULTILINE)
        root = dict(tool.findall((ROOT / "requirements.txt").read_text()))
        dev = dict(tool.findall((ROOT / "ci" / "dev" / "requirements.in").read_text()))

        assert "pytest" in root
        assert {name: dev.get(name) for name in root} == root

    def test_the_seed_image_installs_the_beds_lock(self):
        build = load(self.BED / "docker-compose.yml")["services"]["seed"]["build"]
        if isinstance(build, str):
            build = {"context": build}
        context = self.BED / build["context"]
        dockerfile = context / build.get("dockerfile", "Dockerfile")
        text = dockerfile.read_text().replace("\\\n", " ")
        copies = {
            destination: source
            for source, destination in re.findall(r"^COPY (\S+) (\S+)$", text, re.M)
        }
        installs = [
            " ".join(install.split())
            for line in text.splitlines()
            if line.startswith("RUN ")
            for install in PIP_INSTALL.findall(line)
        ]

        def locate(name):
            return context / copies[name] if name in copies else None

        assert installs
        for command in installs:
            assert install_gap(command, locate) is None, command
        locks = re.findall(r"-r (\S+)", " ".join(installs))
        assert [locate(name) for name in locks] == [self.BED / "requirements.txt"]


class TestRelease:
    """on_release.yml: built once, gated and tested, then the same bytes
    published from protected environments; a dry run on pull requests."""

    PUBLISH_JOBS = {"publish-images": "docker-hub", "publish-packages": "pypi"}
    RELEASE_ONLY = {"publish-images", "publish-packages", "verify", "attest-images"}

    @pytest.fixture
    def workflow(self):
        return load(WORKFLOWS / "on_release.yml")

    @pytest.fixture
    def jobs(self, workflow):
        return workflow["jobs"]

    @pytest.mark.parametrize("job_id", ["version", "build-packages", "test-packages"])
    def test_the_packages_are_built_and_tested_on_their_python(self, jobs, job_id):
        assert setup_python_versions(jobs[job_id]) == [PACKAGES_PYTHON]

    def test_builds_the_wolfi_images_only(self, jobs):
        legs = jobs["build-images"]["strategy"]["matrix"]["include"]

        assert {(leg["repository"], leg["target"]) for leg in legs} == RELEASE_IMAGES
        assert len(legs) == len(RELEASE_IMAGES)

    def test_publishes_every_image_it_builds(self, jobs):
        legs = jobs["publish-images"]["strategy"]["matrix"]["include"]

        assert {leg["repository"] for leg in legs} == {
            repository for repository, _ in RELEASE_IMAGES
        }

    def test_every_dry_run_path_names_files_of_the_repository(self, workflow):
        """A path that names no file never starts the dry run, so a renamed
        file would leave the release untested on the pull request that
        changes it."""
        paths = workflow[True]["pull_request"]["paths"]

        assert [path for path in paths if not any(ROOT.glob(path))] == []

    def test_every_image_of_both_platforms_passes_the_gate_before_any_is_published(
        self, jobs
    ):
        (gate,) = image_gate_runs(jobs["test-images"])
        names = gate.split()

        for repository, _ in RELEASE_IMAGES:
            assert f"{repository}:test" in names
            assert f"{repository}:test-arm64" in names

    def test_the_gate_reads_the_cedar_agent_source_of_its_own_checkout(self, jobs):
        """The release builds its Cedar image from the checkout the gate runs
        in, so the gate's own docker/cedar-agent/source.toml names the binary's
        Cargo.lock."""
        (gate,) = image_gate_runs(jobs["test-images"])

        assert "--cedar-source" not in shlex.split(gate)

    def test_a_dry_run_reads_no_secret_variable_or_environment(self, jobs):
        """The jobs a pull request runs, from a fork too, use nothing
        stored."""
        for job_id, job in jobs.items():
            # A job runs on a release only when its condition requires the release event.
            if re.search(
                r"(^|&& )github\.event_name == 'release'( &&|$)", job.get("if", "")
            ):
                continue
            assert context_reads(job, "secrets") == [], job_id
            assert context_reads(job, "vars") == [], job_id
            assert "environment" not in job, job_id

    def test_a_dry_run_attaches_no_provenance(self, jobs):
        (build,) = [
            step
            for step in steps_of(jobs["build-images"])
            if step.get("uses", "").startswith("docker/build-push-action@")
        ]

        assert build["with"]["provenance"].endswith("|| 'false' }}")
        assert "github.event_name == 'release'" in build["with"]["provenance"]

    @pytest.mark.parametrize("job_id", sorted(PUBLISH_JOBS))
    def test_publishes_on_a_release_only_after_every_test(self, jobs, job_id):
        job = jobs[job_id]

        assert job["if"] == "github.event_name == 'release'"
        assert {"test-images", "test-packages"} <= set(job["needs"])
        assert environment_name(job) == self.PUBLISH_JOBS[job_id]

    def test_publishes_the_packages_only_after_every_image(self, jobs):
        """A PyPI upload can be neither removed nor repeated, and an image
        push can be repeated: a failed image publish must leave PyPI
        untouched."""
        assert "publish-images" in jobs["publish-packages"]["needs"]

    def test_publishes_the_archive_it_tested_without_rebuilding(self, jobs):
        steps = steps_of(jobs["publish-images"])
        runs = "\n".join(step.get("run", "") for step in steps)

        assert "skopeo copy --all --preserve-digests" in runs
        assert '"oci-archive:$ARCHIVE" "docker://$REPOSITORY:$tag"' in runs
        assert not any(
            step.get("uses", "").startswith("docker/build-push-action@")
            for step in steps
        )

    def test_only_the_publish_verify_and_attest_jobs_skip_a_dry_run(self, jobs):
        release_only = {
            job_id
            for job_id, job in jobs.items()
            if job.get("if") == "github.event_name == 'release'"
        }

        assert release_only == self.RELEASE_ONLY

    def test_release_images_carry_provenance_and_an_sbom(self, jobs):
        (build,) = [
            step
            for step in steps_of(jobs["build-images"])
            if step.get("uses", "").startswith("docker/build-push-action@")
        ]

        assert build["with"]["provenance"] == (
            "${{ github.event_name == 'release' && 'mode=max,version=v1' || 'false' }}"
        )
        assert re.fullmatch(
            r"\$\{\{ github\.event_name == 'release' && 'generator=[^']+' \|\| 'false' \}\}",
            build["with"]["sbom"],
        ), build["with"]["sbom"]

    def test_verifies_what_was_published(self, jobs):
        job = jobs["verify"]
        runs = "\n".join(step.get("run", "") for step in steps_of(job))

        assert {"publish-images", "publish-packages"} <= set(job["needs"])
        assert 'verify_release.py image "permitio/opal-$name@sha256:$digest"' in runs
        for _, target in RELEASE_IMAGES:
            assert target in runs
        assert "verify_release.py packages" in runs
        for project in ("opal-common", "opal-client", "opal-server"):
            assert f"--project {project}" in runs

    def test_the_digest_each_image_was_pushed_as_reaches_verify(self, jobs):
        publish = steps_of(jobs["publish-images"])
        (upload,) = [
            step
            for step in publish
            if step.get("uses", "").startswith("actions/upload-artifact@")
        ]
        (download,) = [
            step
            for step in steps_of(jobs["verify"])
            if step.get("uses", "").startswith("actions/download-artifact@")
        ]

        assert upload["with"]["name"] == "digest-${{ matrix.name }}"
        assert download["with"]["pattern"] == "digest-*"

    def test_runs_as_a_dry_run_on_pull_requests(self, workflow):
        # PyYAML reads the key on: as True.
        triggers = workflow[True]

        assert set(triggers) == {"release", "pull_request"}
        # What decides the release's build, its gate and its scanners' versions.
        decides = [
            ".github/workflows/on_release.yml",
            ".github/scripts/image_gate.py",
            ".github/image-waivers.toml",
            ".github/binaries.lock",
            "docker/grype/Dockerfile",
            "docker/Dockerfile",
        ]
        paths = triggers["pull_request"]["paths"]
        assert [
            name for name in decides if not any(fnmatch(name, path) for path in paths)
        ] == []

    def test_installs_the_build_tools_from_their_hashed_lock_only(self, workflow, jobs):
        """semver and packaging compute the version, and setuptools and wheel
        write the sdists and wheels that PyPI gets (Python 3.14 ships no
        setuptools, which each setup.py imports). Each is installed as a wheel
        whose hash ci/release-build/requirements.txt records, never by a name
        that PyPI resolves. test-packages is left out: it installs the built
        wheels as a user does, letting pip find their dependencies, and
        publishes nothing."""
        lock = "ci/release-build/requirements.txt"
        lock_install = f"pip install --require-hashes --only-binary :all: -r {lock}"
        installs = {}
        for job_id, job in jobs.items():
            if job_id == "test-packages":
                continue
            for step in steps_of(job):
                code = code_of(step.get("run", "")).replace("\\\n", " ")
                for found in re.findall(r"\bpip install\b[^\n;&|]*", code):
                    installs.setdefault(job_id, []).append(" ".join(found.split()))

        assert installs == {"version": [lock_install], "build-packages": [lock_install]}
        pins = (ROOT / lock).read_text()
        for tool in ("semver", "packaging", "setuptools", "wheel"):
            assert re.search(rf"^{tool}==\S+ \\$", pins, re.MULTILINE), tool
        assert lock in workflow[True]["pull_request"]["paths"]

    def test_checks_what_the_packages_will_publish_before_it_keeps_them(
        self, workflow, jobs
    ):
        """check_dist.py fails the build when a wheel or an sdist carries a
        test, a conftest.py, a certificate, key or .env file, or a file
        outside its package, so neither the dry run nor the release hands
        such a dist to test-packages and PyPI."""
        steps = steps_of(jobs["build-packages"])
        runs = [code_of(step.get("run", "")) for step in steps]
        (build,) = [
            index
            for index, run in enumerate(runs)
            if "setup.py sdist bdist_wheel" in run
        ]
        (check,) = [
            index
            for index, run in enumerate(runs)
            if ".github/scripts/check_dist.py" in run
        ]
        (keep,) = [
            index
            for index, step in enumerate(steps)
            if step.get("uses", "").startswith("actions/upload-artifact@")
        ]

        assert build < check < keep
        assert "if" not in steps[check]
        assert steps[keep]["with"]["path"] == "packages/opal-*/dist/"
        assert ".github/scripts/check_dist.py packages/opal-*/dist/*" in runs[check]
        assert (
            ".github/scripts/check_dist.py" in workflow[True]["pull_request"]["paths"]
        )

    def test_only_the_pypi_environment_publishes_to_pypi(self, jobs):
        publishers = {
            job_id
            for job_id, job in jobs.items()
            if any(
                step.get("uses", "").startswith("pypa/gh-action-pypi-publish@")
                for step in steps_of(job)
            )
        }

        assert publishers == {"publish-packages"}
        assert environment_name(jobs["publish-packages"]) == "pypi"

    def test_publishes_to_pypi_with_trusted_publishing(self, jobs):
        """An OIDC token of the pypi environment, never a stored PyPI token."""
        job = jobs["publish-packages"]
        publish_steps = [
            step
            for step in steps_of(job)
            if step.get("uses", "").startswith("pypa/gh-action-pypi-publish@")
        ]

        assert job["permissions"]["id-token"] == "write"
        assert publish_steps
        for step in publish_steps:
            assert "password" not in step.get("with", {})
        text = (WORKFLOWS / "on_release.yml").read_text()
        assert "PYPI_TOKEN" not in text
        assert "use-trusted-publishing" not in text

    def test_the_pypi_token_job_runs_nothing_but_the_publish_action(self, jobs):
        """Every step of a job with id-token: write can mint the token PyPI accepts."""
        job = jobs["publish-packages"]

        assert job["permissions"] == {"id-token": "write"}
        for step in steps_of(job):
            assert "run" not in step, step
            assert step["uses"].startswith(
                ("actions/download-artifact@", "pypa/gh-action-pypi-publish@")
            ), step

    def test_changes_nothing_on_the_published_release(self, jobs):
        """The workflow starts once the release is published, and GitHub
        refuses an asset added to an immutable release after that. The
        packages are on PyPI, each file with its attestation."""
        for job_id, job in jobs.items():
            assert job["permissions"].get("contents") != "write", job_id
            assert "upload_url" not in yaml.safe_dump(job), job_id

    def test_the_example_stack_fails_the_release_when_opa_lacks_the_data(
        self, workflow, jobs
    ):
        """jq without -e exits 0 when it prints false, and curl without -f
        on an HTTP error, so a pipe into jq passes whatever OPA holds. The
        script fails when the data never comes, and a change to it runs the
        dry run."""
        runs = [step.get("run", "") for step in steps_of(jobs["test-images"])]
        (stack_up,) = [
            index
            for index, run in enumerate(runs)
            if "docker compose" in run and "up -d" in run
        ]

        assert EXAMPLE_STACK_CHECK in runs
        assert runs.index(EXAMPLE_STACK_CHECK) > stack_up
        assert not any("jq '.result" in run for run in runs)
        assert EXAMPLE_STACK_CHECK in workflow[True]["pull_request"]["paths"]


def makefile_recipe_lines() -> list[str]:
    """The commands the Makefile's targets run: its lines that start with a tab."""
    lines = (ROOT / "Makefile").read_text().splitlines()
    return [line.strip() for line in lines if line.startswith("\t")]


def test_no_make_target_uploads_to_pypi():
    """The release's publish-packages job is the one path to PyPI: it
    publishes what the release tested, with trusted publishing and
    attestations, which an upload from a workstation has neither of."""
    uploads = [
        line for line in makefile_recipe_lines() if "twine" in line or "upload" in line
    ]

    assert uploads == []


def test_the_development_requirements_hold_no_upload_tool():
    """The unit job installs requirements.txt; nothing in the repository runs twine."""
    text = (ROOT / "requirements.txt").read_text()

    assert not re.search(r"^\s*twine\b", text, re.MULTILINE | re.IGNORECASE)


def test_make_help_lists_only_the_targets_the_makefile_has():
    completed = subprocess.run(
        ["make", "--no-print-directory", "-C", str(ROOT), "help"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    listed = re.findall(r"^\s+([a-z][a-z-]*)\s+- ", completed.stdout, re.MULTILINE)
    defined = re.findall(
        r"^([a-z][a-z-]*):", (ROOT / "Makefile").read_text(), re.MULTILINE
    )

    assert completed.returncode == 0, completed.stderr
    assert listed
    assert set(listed) <= set(defined), set(listed) - set(defined)


def test_no_workflow_reads_a_stored_docker_hub_credential():
    """Docker Hub tokens come from OIDC only; builds and scans pull
    anonymously."""
    for path in WORKFLOW_FILES:
        assert "DOCKERHUB_TOKEN" not in path.read_text(), path.name
        assert "DOCKERHUB_USERNAME" not in path.read_text(), path.name


def test_only_the_image_publish_jobs_log_in_to_docker_hub_and_through_oidc():
    logins = [
        (path.name, job_id, step)
        for path, (job_id, job) in (
            (path, item)
            for path in WORKFLOW_FILES
            for item in load(path)["jobs"].items()
        )
        for step in steps_of(job)
        if step.get("uses", "").startswith("docker/login-action@")
    ]

    assert {(name, job_id) for name, job_id, _ in logins} == {
        ("on_release.yml", "publish-images"),
        ("rebuild_images.yml", "publish"),
    }
    for _, _, login in logins:
        assert "password" not in login["with"]
        assert login["with"]["username"] == "${{ vars.DOCKERHUB_ORGANIZATION }}"
        assert login["env"]["DOCKERHUB_OIDC_CONNECTIONID"] == (
            "${{ vars.DOCKERHUB_OIDC_CONNECTIONID }}"
        )


# The jobs that post a failure to Slack, per workflow: the condition they run on. Each runs
# .github/scripts/notify.sh with the webhook of the environment it runs in (NOTIFY_ENVIRONMENTS).
# !cancelled(), not always(): a job that failed or timed out raises the notice, and a run that
# someone cancelled does not.
NOTIFY_CONDITIONS = {
    "tests.yml": (
        "${{ !cancelled() && github.event_name == 'push' && github.ref == 'refs/heads/master'"
        " && needs.ci.result != 'success' }}"
    ),
    "pre-commit.yml": (
        "${{ !cancelled() && github.event_name == 'push' && github.ref == 'refs/heads/master'"
        " && needs.pre-commit.result != 'success' }}"
    ),
    "on_release.yml": (
        "${{ !cancelled() && github.event_name == 'release'"
        " && (contains(needs.*.result, 'failure') || contains(needs.*.result, 'cancelled')) }}"
    ),
    "rebuild_images.yml": (
        "${{ !cancelled() && !inputs.dry-run"
        " && (contains(needs.*.result, 'failure') || contains(needs.*.result, 'cancelled')) }}"
    ),
}


# The environment of each notify job, for the webhook. security-scan admits the branch master only.
# A release runs on its tag, so its notice runs in release-notify, which holds only the webhook and
# admits the release tags.
NOTIFY_ENVIRONMENTS = {
    "tests.yml": "security-scan",
    "pre-commit.yml": "security-scan",
    "on_release.yml": "release-notify",
    "rebuild_images.yml": "security-scan",
}


@pytest.mark.parametrize(("file_name", "condition"), NOTIFY_CONDITIONS.items())
def test_a_failed_gate_on_master_or_a_failed_release_reaches_slack(
    file_name, condition
):
    jobs = load(WORKFLOWS / file_name)["jobs"]
    notify = jobs["notify"]
    runs = [step.get("run", "") for step in steps_of(notify)]

    assert notify["if"] == condition
    assert environment_name(notify) == NOTIFY_ENVIRONMENTS[file_name]
    assert notify["permissions"] == {"contents": "read"}
    assert any(".github/scripts/notify.sh" in run for run in runs)
    # tests.yml and pre-commit.yml: the required check's job; on_release.yml: every job.
    expected = {"tests.yml": {"ci"}, "pre-commit.yml": {"pre-commit"}}
    assert set(notify["needs"]) == expected.get(file_name, set(jobs) - {"notify"})


def test_the_release_notice_alone_runs_in_the_release_notify_environment():
    """Whoever can push a tag can run a workflow in an environment that
    admits tags, so release-notify holds the webhook only, and only the
    release's notice uses it. No job of the release, which runs on its tag,
    asks for security-scan, which admits master only."""
    users = {
        (workflow, job_id)
        for workflow, job_id, job in all_jobs()
        if environment_name(job) == "release-notify"
    }
    release = load(WORKFLOWS / "on_release.yml")["jobs"]
    secrets_read = context_reads(release["notify"], "secrets")

    assert users == {("on_release.yml", "notify")}
    assert set(secrets_read) == {"SECURITY_SLACK_WEBHOOK_URL"}
    assert [
        job_id
        for job_id, job in release.items()
        if environment_name(job) == "security-scan"
    ] == []


def codeowners_rules() -> list[tuple[str, list[str]]]:
    """The rules of .github/CODEOWNERS, in order: (pattern, owners)."""
    text = (WORKFLOWS.parent / "CODEOWNERS").read_text()
    rules = []
    for line in text.splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            pattern, *owners = line.split()
            rules.append((pattern, owners))
    return rules


def test_codeowners_cover_the_repository_and_hold_github_tighter():
    """The catch-all comes first, since the last matching rule wins; the CI and
    release automation has a narrower set of owners than the rest."""
    rules = codeowners_rules()
    owners = dict(rules)

    assert rules[0] == ("*", ["@permitio/r-d"])
    for pattern in ("/.github/", "/.pre-commit-config.yaml", "/.gitleaks.toml"):
        assert owners[pattern], pattern
        assert "@permitio/r-d" not in owners[pattern], pattern
    assert all(owner.startswith("@") for _, found in rules for owner in found)


@pytest.mark.parametrize(
    "path",
    [
        "docker/grype/Dockerfile",
        "ci/script-tests/requirements.in",
        "ci/script-tests/requirements.txt",
        "ci/release-build/requirements.in",
        "ci/release-build/requirements.txt",
        "ci/dev/requirements.in",
        "ci/dev/requirements.txt",
    ],
)
def test_the_ci_files_kept_out_of_github_have_its_owners(path):
    """Dependabot cannot update a file under .github/
    (test_only_the_actions_entry_of_dependabot_reads_under_github), so the
    Grype pin, the workflow scripts' test lock, the release's build tools' lock
    and the unit and mutation jobs' lock live outside it, held by the owners of
    .github all the same. The last matching rule wins."""
    rules = codeowners_rules()
    owners = []
    for pattern, found in rules:
        in_directory = pattern.endswith("/") and path.startswith(pattern.lstrip("/"))
        if pattern == "*" or in_directory or path == pattern.lstrip("/"):
            owners = found

    assert (ROOT / path).is_file()
    assert owners == dict(rules)["/.github/"]


class TestRebuild:
    """rebuild_images.yml: the latest GA release's images with their Wolfi
    packages upgraded, through the release's build, gate, publish and verify
    path."""

    @pytest.fixture
    def workflow(self):
        return load(WORKFLOWS / "rebuild_images.yml")

    @pytest.fixture
    def jobs(self, workflow):
        return workflow["jobs"]

    def test_runs_weekly_and_by_hand(self, workflow):
        triggers = workflow[True]

        assert set(triggers) == {"schedule", "workflow_dispatch"}
        assert set(triggers["workflow_dispatch"]["inputs"]) == {"tag", "dry-run"}

    def test_builds_an_overlay_of_the_release_image_with_attestations(self, jobs):
        (build,) = [
            step
            for step in steps_of(jobs["build"])
            if step.get("uses", "").startswith("docker/build-push-action@")
        ]

        assert build["with"]["file"] == ".github/rebuild/Dockerfile"
        assert build["with"]["target"] == "rebuild"
        assert build["with"]["no-cache"] is True
        assert build["with"]["provenance"] == "mode=max,version=v1"
        assert build["with"]["sbom"].startswith("generator="), build["with"]["sbom"]
        assert build["with"]["platforms"] == "linux/amd64,linux/arm64"

    @pytest.mark.parametrize("job_id", ["build", "publish"])
    def test_covers_every_image_the_release_publishes(self, jobs, job_id):
        legs = jobs[job_id]["strategy"]["matrix"]["include"]

        assert {leg["repository"] for leg in legs} == {
            repository for repository, _ in RELEASE_IMAGES
        }
        assert len(legs) == len(RELEASE_IMAGES)

    def test_every_image_of_both_platforms_passes_the_gate_before_any_is_published(
        self, jobs
    ):
        (gate,) = image_gate_runs(jobs["test"])
        names = gate.split()

        for repository, _ in RELEASE_IMAGES:
            assert f"{repository}:test" in names
            assert f"{repository}:test-arm64" in names
        assert "test" in jobs["publish"]["needs"]

    def test_the_gate_scans_the_cargo_lock_of_the_release_it_rebuilds(self, jobs):
        """The overlay keeps the release's cedar-agent binary, so the gate reads
        the cedar-agent source of the release's checkout, not of this
        workflow's: the Cargo.lock it scans is the one that binary was built
        from. Every release that is rebuilt (0.10.0 on) has that file."""
        steps = steps_of(jobs["test"])
        (release,) = [
            step
            for step in steps
            if step.get("uses", "").startswith("actions/checkout@")
            and step.get("with", {}).get("ref") == "${{ needs.resolve.outputs.tag }}"
        ]
        (gate,) = [step for step in steps if "image_gate.py" in step.get("run", "")]
        arguments = shlex.split(gate["run"])
        source = Path("docker", "cedar-agent", "source.toml")

        assert (ROOT / source).is_file()
        assert "working-directory" not in gate
        assert "--cedar-source" in arguments, gate["run"]
        assert arguments[arguments.index("--cedar-source") + 1] == str(
            Path(release["with"]["path"], source)
        )

    def test_publishes_like_the_release_never_at_the_same_time(self, jobs):
        release = load(WORKFLOWS / "on_release.yml")["jobs"]["publish-images"]
        publish = jobs["publish"]

        assert publish["if"] == "${{ !inputs.dry-run }}"
        assert environment_name(publish) == "docker-hub"
        assert publish["concurrency"] == release["concurrency"]
        assert publish["concurrency"]["cancel-in-progress"] is False
        runs = "\n".join(step.get("run", "") for step in steps_of(publish))
        assert 'for tag in "$TAG-$DATE" "$TAG" latest; do' in runs
        assert "skopeo copy --all --preserve-digests" in runs

    def test_verifies_what_it_published(self, jobs):
        runs = "\n".join(step.get("run", "") for step in steps_of(jobs["verify"]))

        assert "publish" in jobs["verify"]["needs"]
        assert 'verify_release.py image "permitio/opal-$name@sha256:$digest"' in runs
        assert "--target rebuild" in runs
        (upload,) = [
            step
            for step in steps_of(jobs["publish"])
            if step.get("uses", "").startswith("actions/upload-artifact@")
        ]
        assert upload["with"]["name"] == "digest-${{ matrix.name }}"

    def test_the_example_stack_fails_the_rebuild_when_opa_lacks_the_data(self, jobs):
        """As in on_release.yml. The stack runs from the release's checkout,
        which may predate the script, so the script runs from the
        workflow's own."""
        steps = steps_of(jobs["test"])
        runs = [step.get("run", "") for step in steps]
        (stack_up,) = [
            index
            for index, run in enumerate(runs)
            if "docker compose" in run and "up -d" in run
        ]

        assert EXAMPLE_STACK_CHECK in runs
        check = runs.index(EXAMPLE_STACK_CHECK)
        assert check > stack_up
        assert "working-directory" not in steps[check]
        assert not any("jq '.result" in run for run in runs)


def test_the_overlay_keeps_the_release_and_labels_it():
    dockerfile = (WORKFLOWS.parent / "rebuild" / "Dockerfile").read_text()

    assert "FROM ${RELEASE_IMAGE} AS rebuild" in dockerfile
    assert (
        "RUN sed -i -E 's/[<>~=].*//' /etc/apk/world && apk upgrade --no-cache && \\\n"
        "  python /opal/check_trust_store.py\n"
    ) in dockerfile
    assert 'LABEL ac.opal.rebuilt-from="${RELEASE_IMAGE}"' in dockerfile
    assert dockerfile.rstrip().endswith("USER opal")


@pytest.mark.parametrize("file_name", ["on_release.yml", "rebuild_images.yml"])
def test_the_release_and_the_rebuild_name_only_the_published_images(file_name):
    """An image the release no longer publishes is gone from every job: no
    matrix leg builds, gates or pushes it, and no loop loads, checks or
    verifies it. The weekly rebuild would otherwise look for a release image
    that the latest release never pushed."""
    text = (WORKFLOWS / file_name).read_text()
    repositories = {repository for repository, _ in RELEASE_IMAGES}
    names = {repository.removeprefix("permitio/opal-") for repository in repositories}

    assert set(IMAGE_REPOSITORY.findall(text)) == repositories
    loops = IMAGE_NAME_LOOP.findall(text)
    assert loops
    for loop in loops:
        assert sorted(loop.split()) == sorted(names)


_PROPERTY = re.compile(r"\b[a-z_]+(?:\.(?:[a-z_]+|\*))+")


def _lookup(value, keys: list[str]):
    """A property of a context, with GitHub's .* filter over a list; a missing
    property is null."""
    for index, key in enumerate(keys):
        if key == "*":
            return [_lookup(item, keys[index + 1 :]) for item in value or []]
        value = value.get(key) if isinstance(value, dict) else None
    return value


def evaluate(expression: str, context: dict):
    """The value of a GitHub Actions expression, for the subset the tested
    conditions use: properties, string literals, ==, !=, !, &&, ||,
    parentheses, contains() on a list, and success() and cancelled(), which
    read job.status from the context. A value that is one ${{ }} is its
    expression's value, and a value with other text around its ${{ }} parts is
    a string."""
    whole = re.fullmatch(r"\s*\$\{\{(.*?)\}\}\s*", expression, flags=re.S)
    if whole and "${{" not in whole[1]:
        return evaluate(whole[1], context)
    if "${{" in expression:
        parts = re.split(r"\$\{\{(.*?)\}\}", expression, flags=re.S)
        return "".join(
            str(evaluate(part, context)) if odd else part
            for odd, part in zip([False, True] * len(parts), parts)
        )
    python = _PROPERTY.sub(
        lambda found: f"lookup(context, {found[0].split('.')!r})", expression
    )
    python = python.replace("&&", " and ").replace("||", " or ")
    python = re.sub(r"!(?!=)", " not ", python)
    status = _lookup(context, ["job", "status"])
    # Only the workflow's own expressions reach here, in this subset of the syntax.
    return eval(  # noqa: S307
        " ".join(python.split()),
        {
            "lookup": _lookup,
            "context": context,
            "contains": lambda items, item: item in items,
            "success": lambda: status == "success",
            "cancelled": lambda: status == "cancelled",
        },
    )


def mutation_event(event_name: str, action: str = "", labels=(), label: str = ""):
    """The github context of a run of mutation.yml: on pull request 7 for a
    pull_request event."""
    pull_request = event_name == "pull_request"
    event: dict = {}
    if pull_request:
        event = {
            "action": action,
            "pull_request": {"labels": [{"name": name} for name in labels]},
        }
        if label:
            event["label"] = {"name": label}
    return {
        "github": {
            "workflow": "Mutation",
            "event_name": event_name,
            "event": event,
            "ref": "refs/pull/7/merge" if pull_request else "refs/heads/master",
            "run_id": "1234",
        }
    }


class TestMutation:
    """mutation.yml: the capped gate on the lines of a pull request that
    carries the label "mutation", and the weekly full run."""

    @pytest.fixture
    def workflow(self):
        return load(WORKFLOWS / "mutation.yml")

    def test_runs_on_pull_requests_that_change_package_code_and_weekly(self, workflow):
        triggers = workflow[True]

        assert set(triggers) == {"pull_request", "schedule", "workflow_dispatch"}
        assert triggers["pull_request"]["paths"] == ["packages/**/*.py"]
        assert set(triggers["pull_request"]["types"]) == {
            "opened",
            "synchronize",
            "reopened",
            "labeled",
        }

    @pytest.mark.parametrize(
        ("context", "runs", "group"),
        [
            pytest.param(
                mutation_event("pull_request", "labeled", ["mutation"], "mutation"),
                True,
                "Mutation-refs/pull/7/merge",
                id="the label added",
            ),
            pytest.param(
                mutation_event("pull_request", "synchronize", ["bug", "mutation"]),
                True,
                "Mutation-refs/pull/7/merge",
                id="a push with the label",
            ),
            pytest.param(
                mutation_event("pull_request", "opened", ["mutation"]),
                True,
                "Mutation-refs/pull/7/merge",
                id="opened with the label",
            ),
            pytest.param(
                mutation_event("pull_request", "reopened", ["mutation"]),
                True,
                "Mutation-refs/pull/7/merge",
                id="reopened with the label",
            ),
            pytest.param(
                mutation_event("pull_request", "synchronize", ["bug"]),
                False,
                "Mutation-refs/pull/7/merge",
                id="a push without the label",
            ),
            pytest.param(
                mutation_event("pull_request", "opened"),
                False,
                "Mutation-refs/pull/7/merge",
                id="opened without the label",
            ),
            pytest.param(
                mutation_event("pull_request", "labeled", ["mutation", "bug"], "bug"),
                False,
                "Mutation-1234",
                id="another label added beside it",
            ),
            pytest.param(
                mutation_event("pull_request", "labeled", ["bug"], "bug"),
                False,
                "Mutation-1234",
                id="another label added alone",
            ),
            pytest.param(
                mutation_event("schedule"), True, "Mutation-1234", id="weekly"
            ),
            pytest.param(
                mutation_event("workflow_dispatch"), True, "Mutation-1234", id="by hand"
            ),
        ],
    )
    def test_a_pull_request_runs_only_with_the_label_and_another_label_cancels_nothing(
        self, workflow, context, runs, group
    ):
        concurrency = workflow["concurrency"]
        pull_request = context["github"]["event_name"] == "pull_request"

        assert bool(evaluate(workflow["jobs"]["mutation"]["if"], context)) is runs
        assert evaluate(concurrency["group"], context) == group
        assert evaluate(concurrency["cancel-in-progress"], context) is pull_request

    def test_the_full_run_reports_with_the_scripts_own_exit_code(self, workflow):
        (step,) = [
            step
            for step in steps_of(workflow["jobs"]["mutation"])
            if step.get("if") == "github.event_name != 'pull_request'"
        ]

        assert step["run"] == (
            '.github/scripts/mutation_gate.py --full --summary "$GITHUB_STEP_SUMMARY"'
        )

    @pytest.mark.parametrize(
        ("gate_exit", "step_exit"), [(0, 0), (1, 1), (2, 2), (3, 0), (143, 143)]
    )
    def test_a_pull_request_step_passes_an_inconclusive_gate_with_a_warning(
        self, workflow, throwaway_repo, gate_exit, step_exit
    ):
        """The step runs the gate on the pull request's base; exit 3,
        inconclusive, passes the step with a warning annotation, and every
        other exit code is the step's own."""
        (step,) = [
            step
            for step in steps_of(workflow["jobs"]["mutation"])
            if step.get("if") == "github.event_name == 'pull_request'"
        ]
        assert step["env"] == {"BASE": "${{ github.event.pull_request.base.sha }}"}
        throwaway_repo.write(
            ".github/scripts/mutation_gate.py",
            f'#!/usr/bin/env bash\necho "gate: $*"\nexit {gate_exit}\n',
            executable=True,
        )
        throwaway_repo.write("step.sh", step["run"])
        shell = workflow["defaults"]["run"]["shell"].replace("{0}", "step.sh")
        throwaway_repo.write(
            "run-step.sh", f"#!/usr/bin/env bash\nexec {shell}\n", executable=True
        )

        result = throwaway_repo.run(
            "run-step.sh", env={"BASE": "abc123", "GITHUB_STEP_SUMMARY": "summary.md"}
        )

        assert result.returncode == step_exit, result.output
        assert "gate: --base abc123 --summary summary.md" in result.stdout
        warnings = [
            line for line in result.stdout.splitlines() if line.startswith("::warning")
        ]
        if gate_exit == 3:
            assert warnings == [
                "::warning title=Mutation testing inconclusive::The budget left more than a "
                "quarter of the sampled mutants not run, so the score is no verdict. The job "
                "summary says how many ran."
            ]
        else:
            assert warnings == []

    def test_installs_the_coverage_tools_the_script_tests_pin(self):
        """The job installs ci/dev/requirements.txt; mutation_gate.py's tests
        run with the pytest-cov and coverage of ci/script-tests."""
        tools = re.compile(r"^(?:pytest-cov|coverage)==[\d.]+", re.MULTILINE)
        dev = (ROOT / "ci" / "dev" / "requirements.in").read_text()
        script_tests = (ROOT / "ci" / "script-tests" / "requirements.in").read_text()

        assert len(tools.findall(dev)) == 2
        assert sorted(tools.findall(dev)) == sorted(tools.findall(script_tests))

    def test_installs_the_opa_the_unit_tests_use(self, workflow):
        """Without it the inline-OPA tests skip, and their lines look
        uncovered."""
        tests = load(WORKFLOWS / "tests.yml")["jobs"]["build"]
        mutation = workflow["jobs"]["mutation"]

        def opa(job):
            (step,) = [
                s for s in steps_of(job) if s.get("name", "").startswith("Install OPA")
            ]
            return step

        assert opa(mutation)["run"] == opa(tests)["run"]
        assert opa(mutation).get("env") == opa(tests).get("env")


def lock_entry(name: str) -> dict[str, str]:
    """The keys of the [name] entry of .github/binaries.lock."""
    keys: dict[str, str] = {}
    block = ""
    for line in (ROOT / ".github" / "binaries.lock").read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            block = line.strip("[]")
        elif block == name:
            key, value = line.split("=", 1)
            keys[key.strip()] = value.strip()
    assert keys, f".github/binaries.lock has no [{name}] entry"
    return keys


@pytest.mark.parametrize("file_name", ["tests.yml", "mutation.yml"])
def test_ci_tests_on_the_opa_the_client_image_ships(file_name):
    """The OPA the unit tests run OPAL's argv against is the one the
    client image copies in (docker/Dockerfile's opa_tag): the workflow
    installs the version .github/binaries.lock pins, with its sha256
    checked, through fetch-tool.sh."""
    dockerfile = (ROOT / "docker" / "Dockerfile").read_text()
    (shipped,) = re.findall(r"^ARG opa_tag=(\S+)-static$", dockerfile, re.MULTILINE)
    installs = [
        code_of(step["run"])
        for job in load(WORKFLOWS / file_name)["jobs"].values()
        for step in steps_of(job)
        if step.get("name", "").startswith("Install OPA")
    ]

    assert len(installs) == 1
    assert "opa=$(.github/scripts/fetch-tool.sh opa)" in installs[0]
    assert lock_entry("opa")["version"] == shipped


def security_event(schedule: str = "", mode: str = "") -> dict:
    """The contexts of a run of security.yml: a scheduled run on its cron, or
    a manual run in its mode."""
    if schedule:
        return {"github": {"event_name": "schedule", "event": {"schedule": schedule}}}
    return {
        "github": {"event_name": "workflow_dispatch", "event": {}},
        "inputs": {"mode": mode},
    }


def step_env(step: dict, context: dict) -> dict[str, str]:
    """A step's env as the runner sets it for a run: each expression's value,
    and an empty value for the secrets and the step outputs, which the test
    does not have."""
    env = {}
    for name, value in (step.get("env") or {}).items():
        text = str(value)
        if re.search(r"\b(?:secrets|steps)\.", text):
            env[name] = ""
        elif "${{" in text:
            env[name] = str(evaluate(text, context))
        else:
            env[name] = text
    return env


class TestSecurityScan:
    """security.yml's security-scan job: the security scan twice a week and
    in the security mode."""

    @pytest.fixture
    def workflow(self):
        return load(WORKFLOWS / "security.yml")

    @pytest.mark.parametrize(
        "context",
        [
            pytest.param(security_event(schedule="23 4 * * 1,4"), id="twice a week"),
            pytest.param(security_event(mode="security"), id="by hand"),
        ],
    )
    def test_every_run_has_trufflehog_verify_the_history(
        self, workflow, throwaway_repo, context
    ):
        """The scheduled runs pass --trufflehog run as a manual run does, so
        the secrets in the history are verified on the schedule."""
        job = workflow["jobs"]["security-scan"]
        (step,) = [
            step for step in steps_of(job) if "security-scan.sh" in step.get("run", "")
        ]
        throwaway_repo.write(
            ".github/scripts/security-scan.sh",
            '#!/usr/bin/env bash\necho "scan: $*"\n',
            executable=True,
        )
        throwaway_repo.write("step.sh", step["run"])
        shell = workflow["defaults"]["run"]["shell"].replace("{0}", "step.sh")
        throwaway_repo.write(
            "run-step.sh", f"#!/usr/bin/env bash\nexec {shell}\n", executable=True
        )

        result = throwaway_repo.run("run-step.sh", env=step_env(step, context))

        assert evaluate(job["if"], context)
        assert result.returncode == 0, result.output
        assert result.stdout == "scan: --trufflehog run\n"

    def test_the_jobs_own_token_reads_the_dependabot_alerts(self, workflow):
        """The GITHUB_TOKEN reads the alerts only with vulnerability-alerts:
        read, which no other job has."""
        job = workflow["jobs"]["security-scan"]
        (step,) = [
            step for step in steps_of(job) if "security-scan.sh" in step.get("run", "")
        ]
        readers = [
            (file_name, job_id)
            for file_name, job_id, other in all_jobs()
            if "vulnerability-alerts" in other["permissions"]
        ]

        assert step["env"]["DEPENDABOT_ALERTS_TOKEN"] == "${{ github.token }}"
        assert job["permissions"] == {
            "contents": "read",
            "vulnerability-alerts": "read",
        }
        assert readers == [("security.yml", "security-scan")]


# The shell of every step's run:, set once at the top of each workflow.
STRICT_SHELL = "bash --noprofile --norc -euo pipefail {0}"

# The concurrency of a workflow that runs on pull requests: a new push to a pull request cancels
# that pull request's older runs, and nothing else is ever cancelled. mutation.yml's own, stricter
# block is pinned in TestMutation.
PULL_REQUEST_CONCURRENCY = {
    "group": (
        "${{ github.workflow }}-${{ github.event_name == 'pull_request'"
        " && github.ref || github.sha }}"
    ),
    "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
}
PULL_REQUEST_WORKFLOWS = [
    path for path in WORKFLOW_FILES if "pull_request" in load(path)[True]
]

# The branches a push runs a workflow on: the default branch and the release branches.
PUSH_BRANCHES = {"master", "release/**"}

# A GitHub-hosted Ubuntu runner by its version, which changes only when the workflow says so.
VERSIONED_UBUNTU = re.compile(r"ubuntu-\d+\.\d+")


class TestEveryWorkflow:
    """Facts true of every workflow and of every job in one."""

    def test_only_the_ci_job_runs_in_a_cancelled_run(self):
        """always() is true even in a run someone cancelled. The CI job, the
        required check, needs it: a skipped required check counts as passed.
        Everything else that must run after a failure uses !cancelled()."""
        found = [
            (workflow, job_id, step.get("name"))
            for workflow, job_id, job in all_jobs()
            for step in [{"if": job.get("if")}, *steps_of(job)]
            if "always()" in str(step.get("if"))
        ]

        assert found == [("tests.yml", "ci", None)]

    def test_the_stacks_logs_print_after_a_failed_check(self):
        found = {
            (workflow, job_id): step.get("if")
            for workflow, job_id, job in all_jobs()
            for step in steps_of(job)
            if step.get("name") == "Output container logs"
        }

        assert found == {
            ("on_release.yml", "test-images"): "${{ !cancelled() }}",
            ("rebuild_images.yml", "test"): "${{ !cancelled() }}",
        }

    @pytest.mark.parametrize("path", WORKFLOW_FILES, ids=lambda path: path.name)
    def test_runs_every_step_in_the_strict_shell(self, path):
        workflow = load(path)

        assert workflow.get("defaults") == {"run": {"shell": STRICT_SHELL}}
        for job_id, job in workflow["jobs"].items():
            job_run = (job.get("defaults") or {}).get("run") or {}
            assert "shell" not in job_run, f"{path.name}: {job_id} sets its own shell"
            for step in steps_of(job):
                assert "shell" not in step, (
                    f"{path.name}: a step of {job_id} sets a shell"
                )

    def test_the_docs_build_runs_in_the_documentation_directory(self):
        (job,) = load(WORKFLOWS / "docs-build.yml")["jobs"].values()

        assert job["defaults"] == {"run": {"working-directory": "documentation"}}

    @pytest.mark.parametrize(
        ("workflow", "job_id", "job"),
        list(all_jobs()),
        ids=[f"{name}:{job_id}" for name, job_id, _ in all_jobs()],
    )
    def test_every_job_has_a_timeout_and_a_versioned_ubuntu_runner(
        self, workflow, job_id, job
    ):
        assert "timeout-minutes" in job, f"{workflow}: {job_id} has no timeout-minutes"
        assert VERSIONED_UBUNTU.fullmatch(job["runs-on"]), (
            f"{workflow}: {job_id} runs on {job['runs-on']!r}"
        )

    def test_finds_the_pull_request_workflows(self):
        assert {path.name for path in PULL_REQUEST_WORKFLOWS} == {
            "docs-build.yml",
            "e2e-github.yml",
            "mutation.yml",
            "on_release.yml",
            "pre-commit.yml",
            "tests.yml",
        }

    @pytest.mark.parametrize(
        "path",
        [path for path in PULL_REQUEST_WORKFLOWS if path.name != "mutation.yml"],
        ids=lambda path: path.name,
    )
    def test_a_push_to_a_pull_request_cancels_only_its_older_runs(self, path):
        assert load(path)["concurrency"] == PULL_REQUEST_CONCURRENCY

    @pytest.mark.parametrize("path", WORKFLOW_FILES, ids=lambda path: path.name)
    def test_pushes_run_on_the_default_and_release_branches_only(self, path):
        push = load(path)[True].get("push") or {}

        assert set(push.get("branches", [])) <= PUSH_BRANCHES


def e2e_run(
    event_name: str,
    changed: str = "",
    status: str = "success",
    requirements: str = "success",
) -> dict:
    """The contexts of tests.yml's E2E job at its Redis run: the event, the job
    status so far (failure after a failed gate or a failed Postgres run), the
    outcome of the step that installs the suite's requirements, and on a pull
    request what the Redis paths rule said."""
    steps: dict = {"suite_requirements": {"outcome": requirements}}
    if event_name == "pull_request":
        steps["redis_paths"] = {"outputs": {"changed": changed}}
    return {
        "github": {"event_name": event_name},
        "job": {"status": status},
        "steps": steps,
    }


class TestE2eRedis:
    """tests.yml: the E2E job runs the suite on Postgres, and again with the
    servers' broadcast channel on Redis when a pull request changes the Redis
    code (.github/scripts/redis-paths-changed.sh), on every push and on a
    manual run: the release runs no E2E of its own. The Redis run uses the
    images the job built and gated once, and runs whatever the Postgres run
    did, so each reports."""

    POSTGRES_RUN = "python -m pytest"
    REDIS_RUN = "python -m pytest --broadcaster=redis"

    @pytest.fixture
    def workflow(self):
        return load(WORKFLOWS / "tests.yml")

    @pytest.fixture
    def steps(self, workflow):
        return steps_of(workflow["jobs"]["e2e-tests"])

    def suite(self, steps: list[dict], command: str) -> dict:
        (step,) = [step for step in steps if step.get("run", "").strip() == command]
        return step

    def test_runs_the_suite_on_postgres_and_on_redis_only(self, steps):
        runs = [
            step["run"].strip()
            for step in steps
            if step.get("run", "").startswith("python -m pytest")
        ]

        assert runs == [self.POSTGRES_RUN, self.REDIS_RUN]

    def test_the_redis_run_uses_the_images_the_job_built_and_gated(self, steps):
        redis = self.suite(steps, self.REDIS_RUN)
        builds = [
            index
            for index, step in enumerate(steps)
            if step.get("uses", "").startswith("docker/build-push-action@")
        ]
        (gate,) = [
            index
            for index, step in enumerate(steps)
            if "image_gate.py" in step.get("run", "")
        ]

        assert redis["working-directory"] == "app-tests"
        assert redis["env"] == {"OPAL_IMAGE_TAG": "test"}
        assert len(builds) == 2
        assert max(builds) < gate < steps.index(redis)

    def test_the_paths_rule_runs_on_pull_requests_before_the_builds(self, steps):
        (paths,) = [step for step in steps if step.get("id") == "redis_paths"]
        first_build = next(
            step
            for step in steps
            if step.get("uses", "").startswith("docker/build-push-action@")
        )

        assert paths["if"] == "github.event_name == 'pull_request'"
        assert paths["env"] == {
            "BASE": "${{ github.event.pull_request.base.sha }}",
            "HEAD": "${{ github.event.pull_request.head.sha }}",
        }
        assert paths["run"].strip() == (
            '.github/scripts/redis-paths-changed.sh "$BASE" "$HEAD" >>"$GITHUB_OUTPUT"'
        )
        assert steps.index(paths) < steps.index(first_build)

    def test_the_redis_run_waits_for_the_suites_requirements(self, steps):
        (install,) = [step for step in steps if step.get("id") == "suite_requirements"]

        assert "app-tests/requirements.txt" in install["run"]
        assert steps.index(install) < steps.index(self.suite(steps, self.REDIS_RUN))

    @pytest.mark.parametrize(
        ("context", "runs"),
        [
            pytest.param(
                e2e_run("pull_request", changed="true"),
                True,
                id="a pull request that changes the Redis code",
            ),
            pytest.param(
                e2e_run("pull_request", changed="false"),
                False,
                id="a pull request that does not",
            ),
            pytest.param(
                e2e_run("pull_request", status="failure"),
                False,
                id="a pull request without the paths rule's answer",
            ),
            pytest.param(e2e_run("push"), True, id="a push"),
            pytest.param(e2e_run("workflow_dispatch"), True, id="a manual run"),
            pytest.param(
                e2e_run("pull_request", changed="true", status="failure"),
                True,
                id="after a failed gate or a failed Postgres run",
            ),
            pytest.param(
                e2e_run("push", status="failure", requirements="failure"),
                False,
                id="without the suite's requirements",
            ),
            pytest.param(
                e2e_run("push", status="failure", requirements="skipped"),
                False,
                id="after a failed build",
            ),
            pytest.param(
                e2e_run("push", status="cancelled"), False, id="in a cancelled run"
            ),
        ],
    )
    def test_runs_on_a_redis_change_and_on_every_push_and_manual_run(
        self, steps, context, runs
    ):
        condition = self.suite(steps, self.REDIS_RUN)["if"]

        assert bool(evaluate(condition, context)) is runs

    def test_a_skipped_redis_run_leaves_the_ci_check_to_the_e2e_job(self, workflow):
        """The Redis run is a step of the E2E job, not a job of its own: when
        it is skipped the job's result is its other steps', and ci-aggregate.sh
        never sees a skip. A failure still fails the job."""
        jobs = workflow["jobs"]
        redis = self.suite(steps_of(jobs["e2e-tests"]), self.REDIS_RUN)

        assert "e2e-tests" in jobs["ci"]["needs"]
        assert "if" not in jobs["e2e-tests"]
        assert "continue-on-error" not in jobs["e2e-tests"]
        assert "continue-on-error" not in redis

    def test_the_suite_takes_the_broadcaster_the_redis_run_names(self):
        """app-tests/conftest.py adds --broadcaster: postgres by default, and
        redis for this run."""
        tree = ast.parse((ROOT / "app-tests" / "conftest.py").read_text())
        (option,) = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "addoption"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "--broadcaster"
        ]
        keywords = {keyword.arg: keyword.value for keyword in option.keywords}

        assert ast.literal_eval(keywords["choices"]) == ("postgres", "redis")
        assert ast.literal_eval(keywords["default"]) == "postgres"

    def test_the_unit_jobs_redis_is_the_redis_runs(self, workflow):
        """Dependabot moves the image of the Redis run (docker-compose-redis.yml)
        but not the unit job's Redis service, so its pull request fails here
        until the service moves with it."""
        service = workflow["jobs"]["build"]["services"]["redis"]["image"]
        override = load(ROOT / "app-tests" / "docker-compose-redis.yml")["services"]

        assert service == override["broadcast_channel"]["image"]

    def test_the_redis_override_puts_the_broadcast_channel_on_redis(self):
        """app-tests/docker-compose-redis.yml, on top of the E2E stack: the
        broadcast channel runs Redis and is healthy when Redis answers, and the
        servers' broadcast URI, which the stack sets to Postgres, points at it."""
        stack = load(ROOT / "app-tests" / "docker-compose.yml")["services"]
        override = load(ROOT / "app-tests" / "docker-compose-redis.yml")["services"]
        channel = override["broadcast_channel"]

        assert set(override) == {"broadcast_channel", "opal_server"}
        assert channel["image"].startswith("redis:")
        assert channel["healthcheck"]["test"] == ["CMD", "redis-cli", "-e", "ping"]
        assert override["opal_server"]["environment"] == [
            "OPAL_BROADCAST_URI=redis://broadcast_channel:6379"
        ]
        assert [
            variable
            for variable in stack["opal_server"]["environment"]
            if variable.startswith("OPAL_BROADCAST_URI=")
        ] == [
            "OPAL_BROADCAST_URI=postgres://postgres:postgres@broadcast_channel:5432/postgres"
        ]
