"""Facts about .github/workflows that the repository relies on.

Permissions, pinned actions, checkouts without stored credentials, the jobs the CI check needs, the
Python that CI and the release run on, the release's jobs and environments as the one path to PyPI,
the Slack notices, the code owners in .github/CODEOWNERS, what Dependabot updates and how it groups
the updates (.github/dependabot.yml), uv.lock as the one lock that every install takes its packages
from, and what every workflow shares: the strict shell, a timeout and a versioned runner on every
job, the pull request concurrency, and always() only on the jobs that report a run whatever it did.

A change that breaks one of them fails here. A deliberate change, such as a new job or a new write
permission, also edits the fact pinned here.
"""

import ast
import configparser
import json
import re
import shlex
import shutil
import subprocess
import tomllib
from collections.abc import Iterator, Sequence
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import ClassVar, NamedTuple, NoReturn

import pytest
import yaml

from conftest import ScriptRun, ThrowawayRepo

WORKFLOWS = Path(__file__).resolve().parents[2] / "workflows"
WORKFLOW_FILES = sorted(WORKFLOWS.glob("*.y*ml"))
ROOT = Path(__file__).resolve().parents[3]
PACKAGES = ROOT / "packages"
PACKAGE_NAMES = ("opal-common", "opal-client", "opal-server")
# The root pyproject.toml's project: the repository, which is never built or published.
ROOT_PROJECT = "opal-repository"

# The Python that CI tests the three packages on and the release builds them on: the classifier in
# packages/*/pyproject.toml names it, and requires-python admits it and every later Python.
PACKAGES_PYTHON = "3.14"

# The required checks of the branch ruleset: (workflow, job name). CI needs the other jobs of
# tests.yml (CI_NEEDS), so those are not required one by one.
REQUIRED_CHECKS = {
    ("tests.yml", "CI"),
    ("on_release.yml", "Release dry run"),
}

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
    "pre-commit",
    "docs-build",
}
CI_PULL_REQUEST_JOBS = {"dependency-review"}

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

# It says whether a pull request changes what the release builds or runs, by its RELEASE_PATHS.
RELEASE_PATHS_SCRIPT = ".github/scripts/release-paths-changed.sh"

# An image repository named in a workflow, and the image names a workflow's shell loops go through.
IMAGE_REPOSITORY = re.compile(r"permitio/opal-[a-z][a-z-]*")
IMAGE_NAME_LOOP = re.compile(r"for name in ([^;]+); do")

# Every write permission a job has: (workflow, job, scope).
WRITE_PERMISSIONS = {
    ("tests.yml", "dependency-review", "pull-requests"),
    ("security.yml", "gitleaks-history", "security-events"),
    ("on_release.yml", "publish-packages", "id-token"),
    ("on_release.yml", "publish-images", "id-token"),
    ("on_release.yml", "move-latest", "id-token"),
    ("on_release.yml", "attest-images", "id-token"),
    ("on_release.yml", "attest-images", "attestations"),
    ("on_release.yml", "attest-packages", "id-token"),
    ("on_release.yml", "attest-packages", "attestations"),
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

# What a YAML or TOML file of the repository parses into, as parsed() checks it.
type Data = str | int | float | bool | list[Data] | dict[str, Data] | None
type Map = dict[str, Data]
# A workflow, one of its jobs, and one of a job's steps.
type Workflow = Map
type Job = Map
type Step = Map

BOOL_TAG = "tag:yaml.org,2002:bool"


class GithubLoader(yaml.SafeLoader):
    """PyYAML's safe loader with the booleans of YAML 1.2, by which GitHub reads a workflow.

    Only true and false are booleans, so the key on: of a workflow stays the string "on", where
    YAML 1.1 reads on, off, yes and no as booleans too.
    """


GithubLoader.yaml_implicit_resolvers = {
    first: [(tag, regexp) for tag, regexp in resolvers if tag != BOOL_TAG]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
GithubLoader.add_implicit_resolver(
    BOOL_TAG, re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF")
)


def parsed(node: object, path: Path) -> Data:
    """A value that PyYAML or tomllib parsed from a file, checked to be plain data.

    Raises:
        TypeError: The value holds something other than strings, numbers, booleans, nulls, lists
            and mappings with string keys, such as a date.
    """
    match node:
        case None | bool() | int() | float() | str():
            return node
        case list():
            return [parsed(item, path) for item in node]
        case dict():
            return {key_of(key, path): parsed(value, path) for key, value in node.items()}
        case _:
            message = f"{path}: {node!r} is not a string, number, boolean, null, list or mapping"
            raise TypeError(message)


def key_of(key: object, path: Path) -> str:
    """A mapping key of a parsed file, which must be a string.

    Raises:
        TypeError: The key is not a string.
    """
    if not isinstance(key, str):
        message = f"{path}: the mapping key {key!r} is not a string"
        raise TypeError(message)
    return key


def as_map(node: Data, what: str = "a value") -> Map:
    assert isinstance(node, dict), f"{what}: {node!r} is not a mapping"
    return node


def as_list(node: Data, what: str = "a value") -> list[Data]:
    assert isinstance(node, list), f"{what}: {node!r} is not a list"
    return node


def as_str(node: Data, what: str = "a value") -> str:
    assert isinstance(node, str), f"{what}: {node!r} is not a string"
    return node


def map_of(node: Map, key: str) -> Map:
    """A field that holds a mapping, or an empty mapping when the field is unset or null."""
    value = node.get(key)
    return {} if value is None else as_map(value, key)


def list_of(node: Map, key: str) -> list[Data]:
    """A field that holds a list, or an empty list when the field is unset or null."""
    value = node.get(key)
    return [] if value is None else as_list(value, key)


def strs_of(node: Map, key: str) -> list[str]:
    """A field that holds a list of strings, or an empty list when the field is unset or null."""
    return [as_str(item, key) for item in list_of(node, key)]


def text_of(node: Map, key: str) -> str:
    """A field that holds a string, or "" when the field is unset."""
    return as_str(node.get(key, ""), key)


def load(path: Path) -> Map:
    """A YAML file of the repository, read as GitHub reads a workflow."""
    loader = GithubLoader(path.read_text())
    try:
        data = loader.get_single_data()
    finally:
        loader.dispose()
    return as_map(parsed(data, path), str(path))


def toml(path: Path) -> Map:
    """A TOML file of the repository."""
    return as_map(parsed(tomllib.loads(path.read_text()), path), str(path))


def jobs_of(workflow: Workflow) -> dict[str, Job]:
    return {job_id: as_map(job, job_id) for job_id, job in map_of(workflow, "jobs").items()}


def workflow_jobs(file_name: str) -> dict[str, Job]:
    """The jobs of a workflow of .github/workflows, by job id."""
    return jobs_of(load(WORKFLOWS / file_name))


def triggers_of(workflow: Workflow) -> Map:
    """The events that start a workflow: its on: key."""
    return map_of(workflow, "on")


def release_paths() -> list[str]:
    """The paths whose change builds the release's dry run: RELEASE_PATHS of the script."""
    script = (ROOT / RELEASE_PATHS_SCRIPT).read_text()
    (body,) = re.findall(r"^RELEASE_PATHS=\(\n(.*?)^\)$", script, re.DOTALL | re.MULTILINE)
    return shlex.split(body, comments=True)


def builds_the_dry_run(path: str) -> bool:
    """Whether a pull request that changes the file at path builds the release's dry run.

    A path of the script matches as git reads it there: * within one directory, ** across them.
    """
    return any(PurePosixPath(path).full_match(pattern) for pattern in release_paths())


def steps_of(job: Job) -> list[Step]:
    return [as_map(step, "a step") for step in list_of(job, "steps")]


def run_of(step: Step) -> str:
    """A step's run: script, or "" for a step that uses an action."""
    return text_of(step, "run")


def uses_of(node: Map) -> str:
    """The action a step uses, or the workflow a job calls; "" when it names none."""
    return text_of(node, "uses")


def needs_of(job: Job) -> list[str]:
    """The jobs a job needs: needs: names one, or lists them."""
    needs = job.get("needs")
    if isinstance(needs, str):
        return [needs]
    return strs_of(job, "needs")


def matrix_legs(job: Job) -> list[Map]:
    """The legs that a job's matrix includes."""
    matrix = map_of(map_of(job, "strategy"), "matrix")
    return [as_map(leg, "a matrix leg") for leg in list_of(matrix, "include")]


def shell_of(workflow: Workflow) -> str:
    """The shell that runs every run: of a workflow, with {0} for the script."""
    return text_of(map_of(map_of(workflow, "defaults"), "run"), "shell")


def write_step(repo: ThrowawayRepo, workflow: Workflow, step: Step) -> None:
    """Write a step's run: to step.sh, and run-step.sh, which runs it as the runner does."""
    repo.write("step.sh", run_of(step))
    shell = shell_of(workflow).replace("{0}", "step.sh")
    repo.write("run-step.sh", f"#!/usr/bin/env bash\nexec {shell}\n", executable=True)


def executable(name: str) -> str:
    """The absolute path of a command on PATH, so that a test runs the command it found."""
    path = shutil.which(name)
    assert path is not None, f"{name} is not on PATH; the tests need it"
    return path


def tracked(*pathspecs: str) -> list[str]:
    """The files that git tracks in the checkout and the pathspecs match, as paths from the root."""
    listed = subprocess.run(
        [executable("git"), "-C", str(ROOT), "ls-files", "-z", "--", *pathspecs],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return [name for name in listed.stdout.split("\0") if name]


def expressions_in(node: Data) -> list[str]:
    """The text of every expression in a parsed workflow node.

    Each ${{ }} of its strings, mapping keys included, and each if: written without one.
    """
    if isinstance(node, str):
        return [match[1] for match in EXPRESSION.finditer(node)]
    if isinstance(node, list):
        return [found for item in node for found in expressions_in(item)]
    if isinstance(node, dict):
        found: list[str] = []
        for key, value in node.items():
            found.extend(expressions_in(key))
            if key == "if" and isinstance(value, str) and "${{" not in value:
                found.append(value)
            else:
                found.extend(expressions_in(value))
        return found
    return []


def context_reads(node: Data, context: str) -> list[str]:
    """What the expressions in a parsed workflow node read from a context, in order.

    Each property's name, or "*" for the whole context or a name that is computed, such as
    toJSON(secrets) or secrets[format(...)].
    """
    pattern = re.compile(CONTEXT_READ.format(context=context), re.IGNORECASE)
    return [
        match["dotted"] or match["indexed"] or "*"
        for expression in expressions_in(node)
        for match in pattern.finditer(expression)
    ]


def token_reads(node: Data) -> list[str]:
    """The reads of the job's GITHUB_TOKEN that a node names.

    github.token, the github context as a whole, or secrets.GITHUB_TOKEN.
    """
    from_github = [name for name in context_reads(node, "github") if name in {"token", "*"}]
    from_secrets = [
        name for name in context_reads(node, "secrets") if name.upper() == "GITHUB_TOKEN"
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
        pytest.param("${{ secrets[format('{0}', 'A_KEY')] }}", ["*"], id="a computed name"),
        pytest.param("a ${{ secrets.A }} b ${{\n  secrets.B }}", ["A", "B"], id="two expressions"),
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
def test_context_reads_finds_every_form_of_a_read(node: Data, reads: list[str]) -> None:
    assert context_reads(node, "secrets") == reads


@pytest.mark.parametrize(
    ("node", "reads"),
    [
        pytest.param("${{ github.token }}", ["token"], id="github.token"),
        pytest.param("${{ toJSON(github) }}", ["*"], id="the whole github context"),
        pytest.param("${{ secrets.GITHUB_TOKEN }}", ["GITHUB_TOKEN"], id="secrets.GITHUB_TOKEN"),
        pytest.param("${{ github.event.pull_request.head.sha }}", [], id="an event"),
    ],
)
def test_token_reads_finds_the_job_token(node: Data, reads: list[str]) -> None:
    assert token_reads(node) == reads


def all_jobs() -> Iterator[tuple[str, str, Job]]:
    """Each job of every workflow, as (workflow file name, job id, job)."""
    for path in WORKFLOW_FILES:
        for job_id, job in jobs_of(load(path)).items():
            yield path.name, job_id, job


def all_uses(workflow: Workflow) -> list[str]:
    """Every uses: value of a workflow, of its jobs and of their steps."""
    found: list[str] = []
    for job in jobs_of(workflow).values():
        if "uses" in job:
            found.append(uses_of(job))
        found.extend(uses_of(step) for step in steps_of(job) if "uses" in step)
    return found


def setup_python_versions(job: Job) -> list[str]:
    return [
        text_of(map_of(step, "with"), "python-version")
        for step in steps_of(job)
        if uses_of(step).startswith("actions/setup-python@")
    ]


def image_gate_runs(job: Job) -> list[str]:
    """The run: of each step of a job that runs .github/scripts/image_gate.py."""
    return [run_of(step) for step in steps_of(job) if "image_gate.py" in run_of(step)]


def environment_name(job: Job) -> str | None:
    environment = job.get("environment")
    if environment is None:
        return None
    if isinstance(environment, dict):
        return text_of(environment, "name")
    return as_str(environment, "environment")


def code_of(text: str) -> str:
    """The lines of a shell script that are not comments."""
    lines = text.splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#"))


def scripts_that_run_python() -> set[str]:
    """The paths of the scripts in .github/scripts that need the packages' Python.

    Each Python script, and each shell script that runs one, itself or through another shell
    script. The scripts call each other by their path from the repository root.
    """
    scripts = WORKFLOWS.parent / "scripts"
    found = {f".github/scripts/{path.name}" for path in scripts.glob("*.py")}
    shell = {
        f".github/scripts/{path.name}": code_of(path.read_text()) for path in scripts.glob("*.sh")
    }
    grown = True
    while grown:
        grown = False
        for name, code in shell.items():
            if name not in found and any(script in code for script in found):
                found.add(name)
                grown = True
    return found


def steps_that_run_python() -> list[tuple[str, str, Job, int]]:
    """Each step of every workflow whose run: starts a script of scripts_that_run_python().

    As (workflow file name, job id, job, step index).
    """
    scripts = scripts_that_run_python()
    return [
        (workflow, job_id, job, index)
        for workflow, job_id, job in all_jobs()
        for index, step in enumerate(steps_of(job))
        if any(script in code_of(run_of(step)) for script in scripts)
    ]


def test_finds_the_workflows() -> None:
    assert {path.name for path in WORKFLOW_FILES} >= {
        "e2e-github.yml",
        "mutation.yml",
        "on_release.yml",
        "rebuild_images.yml",
        "security.yml",
        "tests.yml",
    }


@pytest.mark.parametrize("path", WORKFLOW_FILES, ids=lambda path: path.name)
def test_every_workflow_sets_read_only_top_level_permissions(path: Path) -> None:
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
def test_every_job_sets_its_permissions(workflow: str, job_id: str, job: Job) -> None:
    assert "permissions" in job, f"{workflow}: job {job_id} has no permissions block"
    assert isinstance(job["permissions"], dict), f"{workflow}: {job_id}: {job['permissions']!r}"


def test_only_the_known_jobs_can_write() -> None:
    writes = {
        (workflow, job_id, scope)
        for workflow, job_id, job in all_jobs()
        for scope, level in map_of(job, "permissions").items()
        if level == "write"
    }

    assert writes == WRITE_PERMISSIONS


@pytest.mark.parametrize("path", WORKFLOW_FILES, ids=lambda path: path.name)
def test_every_remote_action_is_pinned_to_a_commit_with_its_version(path: Path) -> None:
    lines = path.read_text().splitlines()
    uses_lines = [match for line in lines if (match := USES_LINE.match(line))]

    assert sorted(match["ref"] for match in uses_lines) == sorted(all_uses(load(path))), (
        "a uses: in a form this test does not read"
    )
    for match in uses_lines:
        ref = match["ref"]
        if ref.startswith("./"):
            continue
        assert SHA_PIN.match(ref), f"{path.name}: {ref} is not pinned to a full commit SHA"
        assert VERSION_COMMENT.match(match["rest"]), (
            f"{path.name}: {ref} has no '# vX.Y.Z' comment on its line"
        )


def test_one_version_of_an_action_is_one_commit() -> None:
    commits: dict[tuple[str, str], set[str]] = {}
    for path in WORKFLOW_FILES:
        for line in path.read_text().splitlines():
            match = USES_LINE.match(line)
            if not match or match["ref"].startswith("./"):
                continue
            action, sha = str(match["ref"]).split("@")
            version = str(match["rest"]).strip().lstrip("#").strip()
            commits.setdefault((action, version), set()).add(sha)

    assert {key: shas for key, shas in commits.items() if len(shas) > 1} == {}


@pytest.mark.parametrize("path", WORKFLOW_FILES, ids=lambda path: path.name)
def test_every_checkout_keeps_no_credentials(path: Path) -> None:
    for job_id, job in jobs_of(load(path)).items():
        for step in steps_of(job):
            if not uses_of(step).startswith("actions/checkout@"):
                continue
            assert map_of(step, "with").get("persist-credentials") is False, (
                f"{path.name}: a checkout in {job_id} does not set persist-credentials: false"
            )


@pytest.mark.parametrize(("file_name", "check"), sorted(REQUIRED_CHECKS))
def test_the_required_checks_keep_their_names(file_name: str, check: str) -> None:
    jobs = workflow_jobs(file_name)

    assert check in {job.get("name", job_id) for job_id, job in jobs.items()}


@pytest.mark.parametrize("file_name", sorted({file_name for file_name, _ in REQUIRED_CHECKS}))
def test_a_workflow_with_a_required_check_runs_on_every_pull_request(file_name: str) -> None:
    """GitHub leaves the checks of a workflow that a filter skips pending, for good.

    So a paths or branches filter on the pull_request trigger would block every pull request that
    it skips.
    """
    triggers = triggers_of(load(WORKFLOWS / file_name))

    assert "pull_request" in triggers
    assert map_of(triggers, "pull_request") == {}


class TestCiJob:
    """The CI job of tests.yml, the check that the ruleset requires.

    It hands the results of the jobs it needs to ci-aggregate.sh.
    """

    @pytest.fixture
    def jobs(self) -> dict[str, Job]:
        return workflow_jobs("tests.yml")

    @pytest.fixture
    def env(self, jobs: dict[str, Job]) -> Map:
        steps = [step for step in steps_of(jobs["ci"]) if "ci-aggregate.sh" in run_of(step)]
        assert len(steps) == 1, "the CI job runs .github/scripts/ci-aggregate.sh once"
        return map_of(steps[0], "env")

    def test_needs_every_other_job(self, jobs: dict[str, Job]) -> None:
        assert set(needs_of(jobs["ci"])) == set(jobs) - {"ci", "notify"}

    def test_needs_the_pinned_jobs(self, jobs: dict[str, Job]) -> None:
        assert set(needs_of(jobs["ci"])) == CI_NEEDS

    def test_runs_whatever_the_needed_jobs_did(self, jobs: dict[str, Job]) -> None:
        assert jobs["ci"]["if"] == "always()"

    def test_expects_as_many_results_as_it_needs(self, jobs: dict[str, Job], env: Map) -> None:
        assert int(str(env["EXPECTED_JOBS"])) == len(needs_of(jobs["ci"]))

    def test_passes_the_results_and_the_event(self, env: Map) -> None:
        assert env["NEEDS"] == "${{ toJSON(needs) }}"
        assert env["EVENT"] == "${{ github.event_name }}"

    def test_the_jobs_that_run_on_pull_requests_only(self, jobs: dict[str, Job], env: Map) -> None:
        pull_request_jobs = set(as_str(env["PULL_REQUEST_JOBS"]).split())

        assert pull_request_jobs == CI_PULL_REQUEST_JOBS
        for job_id in pull_request_jobs:
            assert jobs[job_id]["if"] == "github.event_name == 'pull_request'"

    def test_every_other_needed_job_runs_on_every_event(
        self, jobs: dict[str, Job], env: Map
    ) -> None:
        pull_request_jobs = set(as_str(env["PULL_REQUEST_JOBS"]).split())
        conditional = {job_id for job_id in needs_of(jobs["ci"]) if "if" in jobs[job_id]}

        assert conditional == pull_request_jobs, (
            "ci-aggregate.sh fails a skipped job that is not in PULL_REQUEST_JOBS"
        )

    def test_the_vuln_job_scans_the_published_ranges_and_runs_their_floors(
        self, jobs: dict[str, Job]
    ) -> None:
        """The vuln job runs vuln.sh and check_floors.py and nothing else.

        vuln.sh resolves the packages' requirements at their floor and ceiling and fails on a
        fixable HIGH or CRITICAL vulnerability. check_floors.py installs each package at its floor
        and fails when a module does not import or a command line does not start. It runs after a
        failed scan too, so one run reports both.
        """
        runs = [step for step in steps_of(jobs["vuln"]) if "run" in step]

        assert [run_of(step) for step in runs] == [
            ".github/scripts/vuln.sh",
            ".github/scripts/check_floors.py",
        ]
        assert runs[1]["if"] == "${{ !cancelled() }}"
        assert jobs["vuln"]["permissions"] == {"contents": "read"}


class TestImageGate:
    """tests.yml's E2E job gates the images it builds on Trivy and Grype."""

    @pytest.fixture
    def jobs(self) -> dict[str, Job]:
        return workflow_jobs("tests.yml")

    def test_the_e2e_job_gates_every_image_the_release_publishes(
        self, jobs: dict[str, Job]
    ) -> None:
        """A pull request that adds a finding to any published image fails, not only the release."""
        (gate,) = image_gate_runs(jobs["e2e-tests"])
        built = {
            text_of(map_of(step, "with"), "tags").strip(): text_of(map_of(step, "with"), "target")
            for step in steps_of(jobs["e2e-tests"])
            if uses_of(step).startswith("docker/build-push-action@")
        }

        for repository, target in RELEASE_IMAGES:
            assert f"{repository}:test" in gate.split()
            assert built[f"{repository}:test"] == target

    @pytest.mark.parametrize(
        ("status", "runs"),
        [
            pytest.param("failure", True, id="only the gate failed"),
            # A pull request's newer commit cancels its older run.
            pytest.param("cancelled", False, id="never after a cancel"),
        ],
    )
    def test_the_e2e_checks_after_the_gate_still_run_when_only_the_gate_failed(
        self, jobs: dict[str, Job], status: str, *, runs: bool
    ) -> None:
        """A blocking finding fails the job, but the E2E still reports."""
        steps = steps_of(jobs["e2e-tests"])
        (index,) = [i for i, step in enumerate(steps) if "image_gate.py" in run_of(step)]
        context: Map = {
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
            assert "!cancelled()" in text_of(step, "if"), step
            assert truthy(evaluate(text_of(step, "if"), context)) is runs, step


@pytest.mark.parametrize("package", PACKAGE_NAMES)
def test_every_package_requires_the_python_ci_runs(package: str) -> None:
    project = map_of(toml(PACKAGES / package / "pyproject.toml"), "project")

    assert project["requires-python"] == f">={PACKAGES_PYTHON}"
    assert f"Programming Language :: Python :: {PACKAGES_PYTHON}" in strs_of(project, "classifiers")


def test_finds_the_jobs_that_run_a_workflow_script() -> None:
    jobs = {(workflow, job_id) for workflow, job_id, _, _ in steps_that_run_python()}

    assert ".github/scripts/security-scan.sh" in scripts_that_run_python()
    assert ".github/scripts/digest-facts.sh" in scripts_that_run_python()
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
    ids=[f"{name}:{job_id}:{index}" for name, job_id, _, index in steps_that_run_python()],
)
def test_a_workflow_script_runs_on_the_packages_python(
    workflow: str, job_id: str, job: Job, index: int
) -> None:
    """A step that runs a workflow script first sets up the packages' Python.

    The scripts are written for 3.14, ruff's target-version, which formats them with syntax that
    older Pythons cannot parse. The runner's own python3 is older, so the job sets up 3.14 before
    the step, with no condition that could skip it.
    """
    setups = [
        step
        for step in steps_of(job)[:index]
        if uses_of(step).startswith("actions/setup-python@") and "if" not in step
    ]

    assert setups, f"{workflow}: {job_id} runs a workflow script before it sets up Python"
    versions = [text_of(map_of(setups[-1], "with"), "python-version")]
    if versions == ["${{ matrix.python-version }}"]:
        versions = strs_of(map_of(map_of(job, "strategy"), "matrix"), "python-version")
    assert versions, (workflow, job_id)
    for version in versions:
        assert version in {PACKAGES_PYTHON, f"{PACKAGES_PYTHON}.x"}, (workflow, job_id)


def uv_setup(job: Job) -> Map:
    """The inputs of a job's one setup-uv step, which pick the uv the job runs."""
    (step,) = [step for step in steps_of(job) if uses_of(step).startswith("astral-sh/setup-uv@")]
    return map_of(step, "with")


class TestTests:
    """tests.yml: the Python of the unit and E2E jobs, and what the packages would publish."""

    @pytest.fixture
    def jobs(self) -> dict[str, Job]:
        return workflow_jobs("tests.yml")

    def test_the_unit_job_runs_on_the_packages_python_only(self, jobs: dict[str, Job]) -> None:
        assert map_of(jobs["build"], "strategy")["matrix"] == {"python-version": [PACKAGES_PYTHON]}

    def test_the_e2e_job_runs_on_the_packages_python(self, jobs: dict[str, Job]) -> None:
        assert setup_python_versions(jobs["e2e-tests"]) == [PACKAGES_PYTHON]

    def test_the_unit_job_checks_what_the_packages_would_publish(
        self, jobs: dict[str, Job]
    ) -> None:
        """The unit job builds the release's dists from the committed files and checks them.

        The release refuses a wheel or an sdist that carries a test module, a conftest.py or a key
        (check_dist.py), and its dry run builds only on a packaging change. The unit job builds the
        same dists from the committed files, with uv build at the uv the release builds with, and
        runs the same check, so the pull request that adds such a file fails, not the release.
        """
        release = workflow_jobs("on_release.yml")["build-packages"]
        release_code = "\n".join(code_of(run_of(step)) for step in steps_of(release))
        packages = "for package in opal-common opal-client opal-server; do"
        (step,) = [
            step
            for step in steps_of(jobs["build"])
            if ".github/scripts/check_dist.py" in run_of(step)
        ]
        code = code_of(run_of(step)).replace("\\\n", " ")

        assert packages in release_code
        assert packages in code
        assert "uv run --frozen --only-group release uv build" in release_code
        assert "uv run --frozen --only-group release uv build" in code
        assert "--no-build-isolation" in release_code
        assert "--no-build-isolation" in code
        assert "git archive HEAD LICENSE packages README.md" in code
        assert 'uv build --quiet "$build/packages/$package"' in code
        assert '.github/scripts/check_dist.py "$build"/dist/*' in code
        assert uv_setup(jobs["build"]) == uv_setup(release)


# The E2E suite, as tests.yml and e2e-github.yml run it: from app-tests, in the app-tests group of
# uv.lock. tests.yml runs it on Postgres, and again with the servers' broadcast channel on Redis.
E2E_SUITE = "uv run --locked --group app-tests pytest"
E2E_POSTGRES_RUN = f'{E2E_SUITE} --junitxml="$RUNNER_TEMP/pytest-e2e.xml"'
E2E_REDIS_RUN = f"{E2E_SUITE} --broadcaster=redis"


class TestE2e:
    """tests.yml: the E2E job runs the pytest suite in app-tests on the stack's own git server.

    It sees no secret. One step names the job's token, which the job's permissions keep to reading
    the repository; the actions read it too, through their inputs' defaults.
    """

    TOKEN_READERS = ("Check the server image's SSH known_hosts and home",)

    @pytest.fixture
    def job(self) -> Job:
        return workflow_jobs("tests.yml")["e2e-tests"]

    def test_installs_the_suite_from_the_lock(self, job: Job) -> None:
        assert "uv sync --locked --group app-tests" in [
            run_of(step).strip() for step in steps_of(job)
        ]

    def test_runs_the_whole_suite_on_the_images_it_built(self, job: Job) -> None:
        (suite,) = [step for step in steps_of(job) if run_of(step).strip() == E2E_POSTGRES_RUN]

        assert suite["working-directory"] == "app-tests"
        assert suite["env"] == {"OPAL_IMAGE_TAG": "test"}
        # It runs on every event, and after a failed image gate, but never after a cancel.
        assert suite["if"] == (
            "${{ !cancelled() && (success() || steps.gate.outcome == 'failure') }}"
        )

    def test_no_step_sees_a_secret(self, job: Job) -> None:
        assert [
            name for name in context_reads(job, "secrets") if name.upper() != "GITHUB_TOKEN"
        ] == []

    def test_only_the_known_hosts_check_names_the_read_only_token(self, job: Job) -> None:
        readers = tuple(text_of(step, "name") for step in steps_of(job) if token_reads(step))
        outside_the_steps = {key: value for key, value in job.items() if key != "steps"}

        assert readers == self.TOKEN_READERS
        assert token_reads(outside_the_steps) == []
        assert job["permissions"] == {"contents": "read"}


class TestE2eGithub:
    """e2e-github.yml: the E2E suite's policy repo tests with the repo on github.com over SSH.

    They run where the deploy key's secret is set, outside the required checks.
    """

    WORKFLOW = "e2e-github.yml"
    DEPLOY_KEY = "${{ secrets.OPAL_TESTS_POLICY_REPO_DEPLOY_KEY }}"

    @pytest.fixture
    def jobs(self) -> dict[str, Job]:
        return workflow_jobs(self.WORKFLOW)

    def test_is_not_a_required_check(self, jobs: dict[str, Job]) -> None:
        assert self.WORKFLOW not in {file_name for file_name, _ in REQUIRED_CHECKS}
        assert not set(jobs) & set(workflow_jobs("tests.yml"))

    def test_runs_weekly_so_the_deploy_key_stays_in_use(self) -> None:
        triggers = triggers_of(load(WORKFLOWS / self.WORKFLOW))

        assert set(triggers) == {"push", "pull_request", "workflow_dispatch", "schedule"}
        (entry,) = list_of(triggers, "schedule")
        minute, hour, day_of_month, month, day_of_week = text_of(as_map(entry), "cron").split()
        assert (day_of_month, month) == ("*", "*")
        assert day_of_week.isdigit()
        assert minute.isdigit()
        assert hour.isdigit()

    def test_runs_only_when_the_deploy_key_is_set(self, jobs: dict[str, Job]) -> None:
        (check,) = steps_of(jobs["deploy-key"])
        lane = jobs["e2e-github-ssh"]

        assert check["env"] == {"DEPLOY_KEY": self.DEPLOY_KEY}
        assert jobs["deploy-key"]["outputs"] == {"present": "${{ steps.check.outputs.present }}"}
        assert lane["needs"] == "deploy-key"
        assert lane["if"] == "needs.deploy-key.outputs.present == 'true'"

    def run_key_check(self, throwaway_repo: ThrowawayRepo, deploy_key: str) -> tuple[str, str, str]:
        """Run the deploy-key job's step as the runner does, with DEPLOY_KEY set to deploy_key.

        Returns:
            Its stdout, its outputs file and its job summary.
        """
        workflow = load(WORKFLOWS / self.WORKFLOW)
        (check,) = steps_of(jobs_of(workflow)["deploy-key"])
        write_step(throwaway_repo, workflow, check)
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
        self, throwaway_repo: ThrowawayRepo
    ) -> None:
        """A Dependabot or fork pull request runs without the secret.

        The run says so in a notice and in the job summary, not only in a skipped job.
        """
        stdout, outputs, summary = self.run_key_check(throwaway_repo, "")

        assert outputs == "present=false\n"
        (notice,) = [line for line in stdout.splitlines() if line.startswith("::notice")]
        assert "OPAL_TESTS_POLICY_REPO_DEPLOY_KEY" in notice
        assert "OPAL_TESTS_POLICY_REPO_DEPLOY_KEY" in summary
        assert "skipped" in summary

    def test_runs_the_lane_quietly_when_the_key_is_in_the_run(
        self, throwaway_repo: ThrowawayRepo
    ) -> None:
        stdout, outputs, summary = self.run_key_check(throwaway_repo, "a deploy key")

        assert outputs == "present=true\n"
        assert stdout == ""
        assert summary == ""

    def test_runs_the_policy_repo_tests_on_the_images_it_built(self, jobs: dict[str, Job]) -> None:
        steps = steps_of(jobs["e2e-github-ssh"])
        builds = {
            text_of(map_of(step, "with"), "target"): text_of(map_of(step, "with"), "tags").strip()
            for step in steps
            if uses_of(step).startswith("docker/build-push-action@")
        }
        (suite,) = [step for step in steps if run_of(step).startswith(E2E_SUITE)]

        assert builds == {
            "client": "permitio/opal-client:test",
            "server": "permitio/opal-server:test",
        }
        assert run_of(suite).strip() == f"{E2E_SUITE} --policy-repo=github -m policy_repo"
        assert suite["working-directory"] == "app-tests"
        assert suite["env"] == {
            "OPAL_IMAGE_TAG": "test",
            "OPAL_TESTS_POLICY_REPO_DEPLOY_KEY": self.DEPLOY_KEY,
        }

    def test_only_the_key_check_and_the_tests_see_the_key(self, jobs: dict[str, Job]) -> None:
        workflow = load(WORKFLOWS / self.WORKFLOW)
        readers = [
            (job_id, text_of(step, "id") or text_of(step, "name"))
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
    """tests.yml: the git command-line tests run in the server image, under its sh, git and ssh."""

    TESTS = PACKAGES / "opal-server" / "opal_server" / "tests"
    DOCKERFILE = ROOT / "docker" / "Dockerfile"

    @pytest.fixture
    def job(self) -> Job:
        return workflow_jobs("tests.yml")["git-cli-in-image"]

    @pytest.fixture
    def command(self, job: Job) -> list[str]:
        (run,) = [run_of(step) for step in steps_of(job) if "docker run" in run_of(step)]
        return run.split()

    def test_builds_the_server_test_target(self, job: Job) -> None:
        (build,) = [
            map_of(step, "with")
            for step in steps_of(job)
            if uses_of(step).startswith("docker/build-push-action@")
        ]

        assert build["target"] == "server-test"
        assert build["push"] is False
        assert build["load"] is True

    def test_runs_the_tests_from_the_checkout_offline_and_lets_none_skip(
        self, command: list[str]
    ) -> None:
        assert command[:4] == ["docker", "run", "--rm", "--init"]
        # As the image's user, not root, for whom the permission tests skip themselves.
        assert "--user 1000:1000" in " ".join(command)
        assert "--network none" in " ".join(command)
        assert "TESTS_REQUIRE_SSHD=1" in command
        assert "TESTS_REQUIRE_GEOMETRIC_REPACK=1" in command
        assert '"$PWD:/src:ro"' in command

    def test_a_build_with_no_target_is_still_the_server_image(self) -> None:
        """Docker builds the last stage when it gets no --target.

        server-test comes after the server stage it builds on, so the last stage is the server.
        """
        lines = [line.strip() for line in self.DOCKERFILE.read_text().splitlines()]
        last = max(i for i, line in enumerate(lines) if line.startswith("FROM "))

        assert lines[last] == "FROM server"
        assert all(not line or line.startswith("#") for line in lines[last + 1 :])

    def test_installs_pytest_from_hashed_requirements(self) -> None:
        assert (
            "pip install --no-cache-dir --require-hashes -r /tmp/server-test-requirements.txt"
            in self.DOCKERFILE.read_text()
        )

    def test_runs_every_git_cli_test_file(self, command: list[str]) -> None:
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


# A pip install, by pip, python -m pip, a venv's "$venv/bin/pip" or uv pip, up to the end of its
# command.
PIP_INSTALL = re.compile(r"\bpip3?[\"']?\s+install\b[^\n;&|]*")
# A uv command that installs or runs the workspace as uv.lock pins it, or exports the lock, up to
# the end of its command.
UV_LOCK_COMMAND = re.compile(r"\buv\s+(?:sync|run|export)\b[^\n;&|]*")
# The options of pip install that take a value, which is not a package to install.
PIP_VALUE_OPTIONS = frozenset({"--only-binary", "--python"})


def commands(pattern: re.Pattern[str], code: str) -> list[str]:
    """The commands that a pattern finds in shell code, each with its whitespace collapsed."""
    return [" ".join(found.split()) for found in pattern.findall(code)]


def exported_locks(code: str) -> frozenset[str]:
    """The files that the uv export commands of shell code write from uv.lock.

    Only an export with --frozen, which takes uv.lock as it is, and without --no-hashes, so that
    every requirement carries its files' hashes. A file's quotes are left out, as install_gap
    leaves them out of the files that pip installs.
    """
    found: set[str] = set()
    for command in commands(UV_LOCK_COMMAND, code):
        words = command.split()
        if words[1] != "export" or "--frozen" not in words or "--no-hashes" in words:
            continue
        for option in ("--output-file", "-o"):
            if option in words:
                found.add(words[words.index(option) + 1].strip("\"'"))
    return frozenset(found)


def install_arguments(words: list[str]) -> tuple[list[str], list[str]]:
    """The requirements files (-r) and the packages that the arguments of a pip install name."""
    files: list[str] = []
    targets: list[str] = []
    index = 0
    while index < len(words):
        word = words[index]
        if word in {"-r", "--requirement"}:
            files.append(words[index + 1])
            index += 2
        elif word in PIP_VALUE_OPTIONS:
            index += 2
        elif word.startswith("-"):
            index += 1
        else:
            targets.append(word)
            index += 1
    return files, targets


def install_gap(command: str, exported: frozenset[str]) -> str | None:
    """Why a pip install takes a package from elsewhere than uv.lock, or None when it does not.

    It may install requirements files (-r) with --require-hashes, each one that a uv export
    --frozen wrote from uv.lock (exported), or the package of its directory (.) with --no-deps and
    --no-build-isolation, which install nothing but the package itself.
    """
    words = [word.strip("\"'") for word in command.split()]
    words = words[words.index("install") + 1 :]
    files, targets = install_arguments(words)
    if targets == ["."] and not files:
        if {"--no-deps", "--no-build-isolation"} <= set(words):
            return None
        return "installs the package of its directory with its dependencies or a build backend"
    gaps: list[str] = []
    if targets:
        gaps.append(f"installs {targets} by name or path")
    if not files:
        gaps.append("installs no requirements file")
    if "--require-hashes" not in words:
        gaps.append("installs without --require-hashes")
    loose = sorted(set(files) - exported)
    if loose:
        gaps.append(f"installs {loose}, which no uv export --frozen wrote from uv.lock")
    return "; ".join(gaps) or None


def dockerfile_runs(path: Path) -> list[str]:
    """The commands of a Dockerfile's RUN instructions, each on one line; comments left out."""
    code = code_of(path.read_text()).replace("\\\n", " ")
    return [
        line.removeprefix("RUN ").strip() for line in code.splitlines() if line.startswith("RUN ")
    ]


class TestImageLock:
    """The images install their Python packages from uv.lock.

    The build exports the image group and the server test group from uv.lock with every file's
    hash, and installs the three OPAL packages on top without their dependencies.
    """

    DOCKERFILE = ROOT / "docker" / "Dockerfile"

    @pytest.fixture
    def code(self) -> list[str]:
        """The lines of docker/Dockerfile that are not comments."""
        lines = self.DOCKERFILE.read_text().splitlines()
        return [line.strip() for line in lines if not line.lstrip().startswith("#")]

    def test_installs_the_image_group_the_packages_and_the_test_group_from_the_lock(
        self, code: list[str]
    ) -> None:
        runs = dockerfile_runs(self.DOCKERFILE)
        installs = [install for run in runs for install in commands(PIP_INSTALL, run)]
        exports = [command for run in runs for command in commands(UV_LOCK_COMMAND, run)]
        package = "pip install --no-cache-dir --no-deps --no-build-isolation ."

        assert installs == [
            (
                "pip install --no-cache-dir --require-hashes --no-deps --only-binary :all:"
                " -r /tmp/requirements.txt"
            ),
            package,
            package,
            package,
            "pip install --no-cache-dir --require-hashes -r /tmp/server-test-requirements.txt",
        ]
        assert exports == [
            (
                "uv export --frozen --no-default-groups --group image --all-packages"
                " --no-emit-workspace --format requirements.txt --output-file /tmp/requirements.txt"
            ),
            (
                "uv export --frozen --only-group server-test --no-emit-workspace"
                " --format requirements.txt --output-file /tmp/server-test-requirements.txt"
            ),
        ]
        assert "COPY pyproject.toml uv.lock ./" in code

    def test_pip_check_follows_every_opal_package_install(self, code: list[str]) -> None:
        package = "pip install --no-cache-dir --no-deps --no-build-isolation . && \\"
        starts = [i for i, line in enumerate(code) if line == package]

        assert len(starts) == len(PACKAGE_NAMES)
        for i in starts:
            assert code[i + 1] == "pip check"


def test_the_image_check_finds_tests_certificates_keys_and_env_files(tmp_path: Path) -> None:
    """The E2E job's check that the images carry none of the packages' tests or credentials.

    It looks for tests, certificates, keys and environment files. This runs its find command on a
    made-up image, with /opal/packages and /opt/venv under tmp_path.
    """
    (step,) = [
        step
        for step in steps_of(workflow_jobs("tests.yml")["e2e-tests"])
        if text_of(step, "name") == "Check that the packages' tests are not in the images"
    ]
    (command,) = re.findall(
        r"""found=\$\(docker run --rm --entrypoint sh "\$image" -c '([^']+)'\)""", run_of(step)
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
        [executable("sh"), "-c", script], capture_output=True, text=True, timeout=30, check=True
    )

    assert sorted(completed.stdout.split()) == sorted(str(tmp_path / p) for p in expected)


# A requirement of a dependency group that pins one version.
EXACT_PIN = re.compile(r"(?P<name>[A-Za-z0-9][\w.-]*)(?:\[[\w,-]+\])?==(?P<version>\S+)")


def pyproject() -> Map:
    """The root pyproject.toml, which holds the workspace and its dependency groups."""
    return toml(ROOT / "pyproject.toml")


def dependency_groups() -> dict[str, list[Data]]:
    """The dependency groups of the root pyproject.toml, by name."""
    groups = map_of(pyproject(), "dependency-groups")
    return {name: as_list(group, name) for name, group in groups.items()}


def group_pins(group: str) -> dict[str, str]:
    """The packages that a dependency group pins exactly: lowercase name to version."""
    pins: dict[str, str] = {}
    for requirement in dependency_groups()[group]:
        if isinstance(requirement, str) and (pin := EXACT_PIN.fullmatch(requirement)):
            pins[pin.group("name").lower()] = pin.group("version")
    return pins


def lock_versions() -> dict[str, str]:
    """The version of each package that uv.lock pins, by name."""
    packages = list_of(toml(ROOT / "uv.lock"), "package")
    return {
        text_of(package, "name"): text_of(package, "version")
        for package in (as_map(entry, "a package of uv.lock") for entry in packages)
    }


def precommit_hooks() -> list[Map]:
    """The hooks of .pre-commit-config.yaml, in order."""
    config = load(ROOT / ".pre-commit-config.yaml")
    return [
        as_map(hook, "a hook")
        for repo in list_of(config, "repos")
        for hook in list_of(as_map(repo, "a hook repository"), "hooks")
    ]


def dependabot_updates() -> list[Map]:
    """The entries of .github/dependabot.yml, in order."""
    config = load(ROOT / ".github" / "dependabot.yml")
    return [as_map(update, "an update entry") for update in list_of(config, "updates")]


def entry_directories(update: Map) -> list[str]:
    """An entry's directories, as paths from the repository root."""
    if "directories" in update:
        found = strs_of(update, "directories")
    else:
        found = [text_of(update, "directory")]
    return [directory.strip("/") or "." for directory in found]


def ecosystem_entries(*ecosystems: str) -> list[Map]:
    """The entries of dependabot.yml of the given package ecosystems, in order."""
    return [
        update
        for update in dependabot_updates()
        if text_of(update, "package-ecosystem") in ecosystems
    ]


class TestUvLock:
    """uv.lock is the one lock of the repository's Python packages.

    The images, the test images, the scope bed's seed image and every CI job install from it, and
    one Dependabot entry, of the uv ecosystem, updates it with the ranges it is resolved from.
    """

    def test_is_the_only_lock(self) -> None:
        assert (ROOT / "uv.lock").is_file()
        assert tracked("*requirements*.txt", "*requirements*.in") == []

    def test_every_dockerfile_install_takes_its_packages_from_the_lock(self) -> None:
        """A Dockerfile installs only what a uv export --frozen of the same RUN wrote.

        Each pip install takes the requirements that the export wrote from uv.lock with every
        file's hash, or an OPAL package without its dependencies; none installs a requirements
        file of the checkout.
        """
        dockerfiles = tracked("*Dockerfile")
        gaps: list[str] = []
        for name in dockerfiles:
            for run in dockerfile_runs(ROOT / name):
                exported = exported_locks(run)
                for command in commands(PIP_INSTALL, run):
                    gap = install_gap(command, exported)
                    if gap is not None:
                        gaps.append(f"{name}: {command}: {gap}")

        assert {"docker/Dockerfile", "app-tests/git-leak/seed/Dockerfile"} <= set(dockerfiles)
        assert gaps == []

    def test_one_dependabot_entry_owns_the_lock_and_it_is_uv(self) -> None:
        """The uv entry at the root reads uv.lock and the workspace's members, the packages."""
        owners = [
            (text_of(update, "package-ecosystem"), entry_directories(update))
            for update in ecosystem_entries("pip", "uv")
        ]
        workspace = map_of(map_of(map_of(pyproject(), "tool"), "uv"), "workspace")

        assert owners == [("uv", ["."])]
        assert strs_of(workspace, "members") == [f"packages/{name}" for name in PACKAGE_NAMES]

    def test_a_hook_checks_the_lock_against_every_pyproject(self) -> None:
        (hook,) = [hook for hook in precommit_hooks() if hook["id"] == "uv-lock"]
        checked = ["uv.lock", "pyproject.toml"]
        checked += [f"packages/{name}/pyproject.toml" for name in PACKAGE_NAMES]

        assert hook["entry"] == "uv lock --check"
        assert hook["pass_filenames"] is False
        for path in checked:
            assert re.search(text_of(hook, "files"), path), path

    def test_the_workflow_scripts_tests_run_on_the_packages_python(self) -> None:
        """The tests run on the Python of .python-version, which the job sets up."""
        job = workflow_jobs("tests.yml")["pre-commit"]
        (version,) = setup_python_versions(job)
        (tests,) = [run_of(step) for step in steps_of(job) if "pytest" in run_of(step)]

        assert version == PACKAGES_PYTHON
        assert tests.startswith("uv run --locked pytest")
        assert (ROOT / ".python-version").read_text().strip() == PACKAGES_PYTHON

    def test_a_pull_request_adds_only_releases_older_than_their_cutoff(self) -> None:
        """lock_age.py checks the releases a pull request adds to uv.lock against its base's lock.

        uv lock --check passes a lock that holds a younger file when the lock records the same
        settings. The base's lock comes from the history, which the full checkout holds.
        """
        job = workflow_jobs("tests.yml")["pre-commit"]
        (checkout,) = [
            step for step in steps_of(job) if uses_of(step).startswith("actions/checkout@")
        ]
        (check,) = [step for step in steps_of(job) if ".github/scripts/lock_age.py" in run_of(step)]
        code = code_of(run_of(check))

        assert map_of(checkout, "with")["fetch-depth"] == 0
        assert check["if"] == "github.event_name == 'pull_request'"
        assert map_of(check, "env") == {"BASE": "${{ github.event.pull_request.base.sha }}"}
        assert 'git show "$BASE:uv.lock" >"$base"' in code
        assert '.github/scripts/lock_age.py "$base" uv.lock' in code


def test_expected_hooks_counts_the_hooks_that_run_on_every_file() -> None:
    """EXPECTED_HOOKS of the pre-commit job of tests.yml counts the hooks that run on files.

    prek-count.sh fails the job when another number of hooks reports. `prek run --all-files` runs
    the hooks of the pre-commit stage, which leaves out the commit-msg one.
    """
    default_stages = strs_of(load(ROOT / ".pre-commit-config.yaml"), "default_stages")
    hooks = [
        hook["id"]
        for hook in precommit_hooks()
        if "pre-commit" in (strs_of(hook, "stages") if "stages" in hook else default_stages)
    ]

    expected = map_of(workflow_jobs("tests.yml")["pre-commit"], "env")["EXPECTED_HOOKS"]
    assert int(str(expected)) == len(hooks)


STRICT_PYTEST = {"--strict-markers", "--strict-config", "-ra"}


@pytest.mark.parametrize("path", tracked("pytest.ini", "*/pytest.ini"))
def test_every_suite_run_from_its_own_directory_is_strict(path: str) -> None:
    """An unknown marker or setting fails the run, as does an xfail test that passes."""
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(ROOT / path)
    settings = parser["pytest"]

    assert set(settings["addopts"].split()) >= STRICT_PYTEST
    assert settings.getboolean("xfail_strict") is True


def test_the_unit_tests_are_strict() -> None:
    settings = map_of(map_of(toml(ROOT / "pyproject.toml"), "tool"), "pytest")

    assert set(strs_of(settings, "addopts")) >= STRICT_PYTEST
    assert settings["xfail_strict"] is True


@pytest.mark.parametrize("hook_id", ["shellcheck", "shfmt"])
def test_the_shell_hooks_check_every_shell_script_of_the_repository(hook_id: str) -> None:
    """Each finds the scripts by their shebang or extension, wherever they are."""
    (hook,) = [hook for hook in precommit_hooks() if hook["id"] == hook_id]
    scripts = tracked("*.sh")

    assert "files" not in hook
    assert "exclude" not in hook
    assert [path for path in scripts if not path.startswith(".github/")] != []


class TestRedisMajors:
    """Dependabot proposes redis updates, majors included, as for any other package.

    The Redis broadcaster turns redis-py's retries off in the API of redis-py 6 and later, so
    nothing holds a redis major back any more: the uv entry moves opal-server's range and uv.lock,
    which the images and the unit tests install from. An ignore of redis, of any update type,
    would leave the range on a line that gets no more fixes.
    """

    def test_dependabot_updates_the_redis_range_and_the_lock(self) -> None:
        (entry,) = ecosystem_entries("uv")
        server = map_of(toml(PACKAGES / "opal-server" / "pyproject.toml"), "project")

        assert entry_directories(entry) == ["."]
        assert any(
            requirement.startswith("redis") for requirement in strs_of(server, "dependencies")
        )

    def test_dependabot_holds_back_no_redis_update(self) -> None:
        held_back = [
            (text_of(entry, "package-ecosystem"), ignore)
            for entry in dependabot_updates()
            for ignore in list_of(entry, "ignore")
            if fnmatchcase("redis", text_of(as_map(ignore), "dependency-name").lower())
        ]

        assert held_back == []


def test_only_the_actions_entry_of_dependabot_reads_under_github() -> None:
    """Every entry but the actions one updates files outside .github.

    GitHub refuses a Dependabot pull request that changes a file under .github/ unless it updates
    GitHub Actions (dependabot/dependabot-core#15721): the update fails with
    dependency_file_not_supported.
    """
    under_github = [
        (text_of(update, "package-ecosystem"), directory)
        for update in dependabot_updates()
        if update["package-ecosystem"] != "github-actions"
        for directory in entry_directories(update)
        if PurePosixPath(directory).parts[:1] == (".github",)
    ]

    assert under_github == []


# The semver levels of a version update, which a group takes all of when it names none.
UPDATE_LEVELS = ["major", "minor", "patch"]


def group_of(update: Map, package: str, level: str) -> str | None:
    """The group of an entry whose pull request takes a version update of a package.

    Dependabot puts an update in the first group, in the file's order, whose patterns match the
    package's name and whose update types hold the update's level.

    Args:
        update: The entry of dependabot.yml.
        package: The dependency's name.
        level: major, minor or patch.

    Returns:
        The group's name, or None when the update gets a pull request of its own.
    """
    for name, group in map_of(update, "groups").items():
        settings = as_map(group, name)
        if settings.get("applies-to", "version-updates") != "version-updates":
            continue
        if level not in (strs_of(settings, "update-types") or UPDATE_LEVELS):
            continue
        if any(fnmatchcase(package, pattern) for pattern in strs_of(settings, "exclude-patterns")):
            continue
        if any(fnmatchcase(package, pattern) for pattern in strs_of(settings, "patterns")):
            return name
    return None


def test_every_dependabot_entry_runs_weekly_with_a_cooldown_and_a_limit() -> None:
    """What the header of dependabot.yml says of every entry."""
    for update in dependabot_updates():
        where = (update["package-ecosystem"], entry_directories(update))

        assert update["schedule"] == {"interval": "weekly", "day": "monday"}, where
        assert map_of(update, "cooldown")["default-days"] == 7, where
        assert update["open-pull-requests-limit"] == 5, where


@pytest.mark.parametrize("level", ["minor", "patch"])
def test_every_dependabot_entry_groups_minor_and_patch_updates(level: str) -> None:
    """A week's minor and patch updates of one entry come as one pull request."""
    ungrouped = [
        (update["package-ecosystem"], entry_directories(update))
        for update in dependabot_updates()
        if group_of(update, "any-dependency", level) is None
    ]

    assert ungrouped == []


def test_no_dependabot_group_takes_the_majors_of_two_packages() -> None:
    """A major update arrives alone, where a failure points at it.

    A major can break what uses the package.
    """
    shared = []
    for update in dependabot_updates():
        ecosystem = text_of(update, "package-ecosystem")
        for name, group in map_of(update, "groups").items():
            settings = as_map(group, name)
            patterns = strs_of(settings, "patterns")
            if settings.get("applies-to", "version-updates") != "version-updates":
                continue
            if "major" not in (strs_of(settings, "update-types") or UPDATE_LEVELS):
                continue
            if len(patterns) != 1 or "*" in patterns[0]:
                shared.append((ecosystem, name, patterns))

    assert shared == []


class TestDependabotUvGroups:
    """The groups of the uv entry, which reads the packages' ranges and the dependency groups.

    Each minor or patch update lands in one pull request; a major arrives alone.
    """

    @pytest.fixture
    def entry(self) -> Map:
        (entry,) = ecosystem_entries("uv")
        return entry

    @pytest.mark.parametrize(
        ("package", "level", "group"),
        [
            ("pytest", "minor", "minor-and-patch"),
            ("pytest-asyncio", "patch", "minor-and-patch"),
            ("pytest", "major", None),
            ("fastapi", "minor", "minor-and-patch"),
            ("fastapi", "major", None),
            ("redis", "major", None),
            ("gitpython", "major", None),
        ],
    )
    def test_an_update_lands_in_its_group(
        self, entry: Map, package: str, level: str, group: str | None
    ) -> None:
        assert group_of(entry, package, level) == group


def test_dependabot_leaves_opals_own_packages_alone_and_no_other() -> None:
    """The lock takes OPAL's packages from the workspace, at version 0.0.0.

    PyPI has their releases, and an update to one of those fails Dependabot's job: uv cannot put it
    in the lock. A rule that names no versions and no update types ignores every update.
    """
    (entry,) = ecosystem_entries("uv")
    rules = [as_map(rule, "an ignore rule") for rule in list_of(entry, "ignore")]
    ignored = [
        name
        for name in lock_versions()
        for rule in rules
        if fnmatchcase(name, text_of(rule, "dependency-name"))
    ]

    assert sorted(ignored) == sorted([*PACKAGE_NAMES, ROOT_PROJECT])
    assert [set(rule) for rule in rules] == [{"dependency-name"}]


class TestRootProject:
    """The root pyproject.toml is a project that is not a package, so that Dependabot keeps floors.

    Dependabot widens a range of packages/*/pyproject.toml only when it leaves out the new version,
    instead of raising it to that version, when the root project counts as a library: it has a
    description and a name that PyPI does not have (check_pypi_for_library_match in
    python/lib/dependabot/python/update_checker.rb of dependabot/dependabot-core). GitHub does not
    pass versioning-strategy to the uv updater, so nothing else keeps the floors.
    """

    def test_is_a_library_to_dependabot_and_never_built(self) -> None:
        project = map_of(pyproject(), "project")
        uv = map_of(map_of(pyproject(), "tool"), "uv")

        assert project["name"] == ROOT_PROJECT
        assert text_of(project, "description")
        assert ROOT_PROJECT not in PACKAGE_NAMES
        assert uv["package"] is False
        assert "build-system" not in pyproject()

    def test_installs_nothing_of_its_own(self) -> None:
        """Its dependencies are the groups', which uv sync and the exports choose by name."""
        project = map_of(pyproject(), "project")

        assert project.get("dependencies", []) == []
        assert "optional-dependencies" not in project


class TestDependabotCompose:
    """Dependabot moves the images that the compose files pin by tag and digest.

    It moves them as it moves the FROM lines of the Dockerfiles: a pin that nothing moves keeps
    every vulnerability found after it was set.
    """

    # Dependabot's compose fetcher reads the files of an entry's directory whose names match this
    # pattern, found anywhere in the name, in any case: FILENAME_REGEX in
    # docker/lib/dependabot/docker_compose/file_fetcher.rb of dependabot/dependabot-core.
    NAME = re.compile(r"(docker-)?compose(-\w+)?(?>\.[\w-]+)?\.ya?ml", re.IGNORECASE | re.ASCII)

    def entries(self) -> list[Map]:
        return ecosystem_entries("docker-compose")

    def read_by_dependabot(self) -> set[str]:
        """The files that the docker-compose entries read, as paths from the repository root."""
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
        found = set()
        for relative in tracked("*compose*.yml", "*compose*.yaml"):
            services = map_of(load(ROOT / relative), "services")
            images = [text_of(as_map(spec, relative), "image") for spec in services.values()]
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
    def test_the_name_pattern_is_dependabots(self, name: str, *, read: bool) -> None:
        assert bool(self.NAME.search(name)) is read

    def test_one_entry_reads_the_compose_files_ci_runs(self) -> None:
        assert [sorted(entry_directories(u)) for u in self.entries()] == [
            ["app-tests", "app-tests/git-leak", "docker"]
        ]

    def test_each_directory_of_the_entry_holds_a_file_dependabot_reads(self) -> None:
        directories = [d for u in self.entries() for d in entry_directories(u)]
        read = self.read_by_dependabot()

        assert directories
        assert [d for d in directories if not any(Path(f).parent == Path(d) for f in read)] == []

    def test_every_image_pinned_by_digest_is_in_a_file_dependabot_reads(self) -> None:
        pinned = self.pinned_by_digest()

        assert pinned
        assert sorted(pinned - self.read_by_dependabot()) == []


class TestE2eScopes:
    """tests.yml: the scope bed runs once, with its base compose file alone.

    Scope sources are fetched with git only.
    """

    BED = ROOT / "app-tests" / "git-leak"
    SUITE = "uv run --locked --group git-leak pytest"

    @pytest.fixture
    def job(self) -> Job:
        return workflow_jobs("tests.yml")["e2e-scopes"]

    @pytest.fixture
    def run(self, job: Job) -> Step:
        (step,) = [step for step in steps_of(job) if run_of(step).startswith(self.SUITE)]
        return step

    def test_runs_once(self, job: Job) -> None:
        assert "strategy" not in job
        assert job["name"] == "Scope E2E"

    def test_runs_the_base_compose_file_alone(self, run: Step) -> None:
        assert run["working-directory"] == "app-tests/git-leak"
        assert map_of(run, "env")["COMPOSE_FILE"] == "docker-compose.yml"
        assert sorted(p.name for p in self.BED.glob("docker-compose*.yml")) == [
            "docker-compose.yml"
        ]

    def test_runs_the_backend_check(self, run: Step) -> None:
        assert "test_backend.py" in run_of(run).split()

    def test_installs_the_bed_from_the_lock(self, job: Job) -> None:
        assert "uv sync --locked --group git-leak" in [
            run_of(step).strip() for step in steps_of(job)
        ]


# The pip installs of a workflow that take no hashed lock: (workflow, job id, the start of the
# command).
UNLOCKED_INSTALLS = {
    # test-packages installs the release's own wheels into a venv of its own as a user does: pip
    # from uv.lock with its hashes, then the wheels, whose dependencies pip finds on PyPI. It
    # publishes nothing.
    (
        "on_release.yml",
        "test-packages",
        'pip" install "$PACKAGES"/opal-common/dist/*.whl',
    ),
    # A package the step writes, with no dependencies, installed in an image built FROM the
    # client, as the docs add a custom fetch provider.
    ("tests.yml", "e2e-tests", "pip install --user --no-build-isolation /tmp/fetcher"),
}


def workflow_installs() -> list[tuple[str, str, str, frozenset[str]]]:
    """Each pip install that a run step of a workflow runs.

    As (workflow, job id, command, the files that a uv export --frozen of the step wrote).
    """
    found = []
    for workflow, job_id, job in all_jobs():
        for step in steps_of(job):
            code = code_of(run_of(step)).replace("\\\n", " ")
            exported = exported_locks(code)
            found.extend(
                (workflow, job_id, command, exported) for command in commands(PIP_INSTALL, code)
            )
    return found


def workflow_uv_commands() -> list[tuple[str, str, str]]:
    """Each uv sync, uv run and uv export that a run step of a workflow runs.

    As (workflow, job id, command).
    """
    return [
        (workflow, job_id, command)
        for workflow, job_id, job in all_jobs()
        for step in steps_of(job)
        for command in commands(UV_LOCK_COMMAND, code_of(run_of(step)).replace("\\\n", " "))
    ]


def is_unlocked(workflow: str, job_id: str, command: str) -> bool:
    return any(
        (workflow, job_id) == (allowed_workflow, allowed_job) and command.startswith(start)
        for allowed_workflow, allowed_job, start in UNLOCKED_INSTALLS
    )


class TestHashedInstalls:
    """Every install of a workflow's run: steps takes its packages from uv.lock.

    uv.lock records each file's sha256, so such a run installs the files the lock was reviewed
    with, never what PyPI resolves on the day (prek's installs of the hooks are pinned by version
    only): uv sync and uv run with --locked, or pip with --require-hashes on what a uv export
    --frozen wrote. The unit and mutation jobs install the workspace with uv sync --locked, and the
    scope bed's seed image installs the bed's group of the lock.
    """

    BED = ROOT / "app-tests" / "git-leak"

    def test_every_workflow_install_takes_its_packages_from_a_hashed_lock(self) -> None:
        gaps = []
        for workflow, job_id, command, exported in workflow_installs():
            if is_unlocked(workflow, job_id, command):
                continue
            gap = install_gap(command, exported)
            if gap is not None:
                gaps.append(f"{workflow}: {job_id}: {command}: {gap}")

        assert gaps == []

    def test_every_uv_command_of_a_workflow_keeps_to_the_lock(self) -> None:
        """--locked fails when uv.lock is out of date, and --frozen takes it as it is."""
        unlocked = [
            (workflow, job_id, command)
            for workflow, job_id, command in workflow_uv_commands()
            if not {"--locked", "--frozen"} & set(command.split())
        ]

        assert unlocked == []

    def test_finds_every_kind_of_install(self) -> None:
        installs = [command for _, _, command, _ in workflow_installs()]
        uv_commands = [command for _, _, command in workflow_uv_commands()]

        assert any(c.startswith("pip install --quiet") for c in installs)
        assert any(c.startswith('pip" install') for c in installs)
        assert "uv sync --locked" in uv_commands
        assert any(c.startswith("uv run --locked") for c in uv_commands)

    def test_every_install_left_unlocked_is_still_there(self) -> None:
        installs = workflow_installs()

        for workflow, job_id, start in UNLOCKED_INSTALLS:
            assert any(
                (found_workflow, found_job) == (workflow, job_id) and command.startswith(start)
                for found_workflow, found_job, command, _ in installs
            ), (workflow, job_id, start)

    @pytest.mark.parametrize(
        ("workflow", "job_id"), [("tests.yml", "build"), ("mutation.yml", "mutation")]
    )
    def test_the_unit_and_mutation_jobs_install_the_workspace_from_the_lock(
        self, workflow: str, job_id: str
    ) -> None:
        """The job installs the three packages and the dev group as uv.lock pins them."""
        codes = [code_of(run_of(step)) for step in steps_of(workflow_jobs(workflow)[job_id])]
        syncs = [
            command
            for code in codes
            for command in commands(UV_LOCK_COMMAND, code)
            if command.startswith("uv sync")
        ]

        assert syncs == ["uv sync --locked"]
        assert [command for code in codes for command in commands(PIP_INSTALL, code)] == []

    def test_every_dependency_group_holds_exact_pins_only(self) -> None:
        """The test tools that CI runs are pins that only a reviewed change moves.

        The unit and mutation jobs install the dev group, which includes server-test, the group of
        pytest and its plugins. Each requirement of every group is one exact version, but the dev
        group's three packages of the workspace, which uv takes from their directories.
        """
        groups = dependency_groups()
        loose = [
            (name, requirement)
            for name, group in groups.items()
            for requirement in group
            if isinstance(requirement, str)
            and not EXACT_PIN.fullmatch(requirement)
            and not (name == "dev" and requirement in PACKAGE_NAMES)
        ]
        sources = map_of(map_of(pyproject(), "tool"), "uv")["sources"]

        assert {"include-group": "server-test"} in groups["dev"]
        assert set(PACKAGE_NAMES) <= {item for item in groups["dev"] if isinstance(item, str)}
        assert sources == {package: {"workspace": True} for package in PACKAGE_NAMES}
        assert "pytest" in group_pins("server-test")
        assert loose == []

    @pytest.mark.parametrize("package", PACKAGE_NAMES)
    def test_a_package_declares_no_source_of_its_own(self, package: str) -> None:
        """The root's workspace sources, which uv applies to every member, are the only ones."""
        tool_uv = map_of(map_of(toml(PACKAGES / package / "pyproject.toml"), "tool"), "uv")

        assert "sources" not in tool_uv

    def test_the_seed_image_installs_the_beds_group_of_the_lock(self) -> None:
        seed = map_of(map_of(load(self.BED / "docker-compose.yml"), "services"), "seed")
        build = map_of(seed, "build")
        context = (self.BED / text_of(build, "context")).resolve()
        dockerfile = context / text_of(build, "dockerfile")
        runs = dockerfile_runs(dockerfile)
        installs = [
            (command, exported_locks(run)) for run in runs for command in commands(PIP_INSTALL, run)
        ]
        exports = [command for run in runs for command in commands(UV_LOCK_COMMAND, run)]

        # The repository root, whose uv.lock the image exports from.
        assert context == ROOT
        assert "COPY pyproject.toml uv.lock ./" in dockerfile.read_text()
        assert exports == [
            (
                "uv export --frozen --only-group git-leak --no-emit-workspace"
                " --format requirements.txt --output-file /tmp/requirements.txt"
            )
        ]
        assert installs
        for command, exported in installs:
            assert install_gap(command, exported) is None, command


class TestRelease:
    """on_release.yml: built once, gated and tested, then the same bytes published.

    The jobs that publish run in protected environments, and a pull request that changes what the
    release builds or runs gets a dry run, which one check reports.
    """

    PUBLISH_JOBS: ClassVar[dict[str, str]] = {
        "publish-images": "docker-hub",
        "publish-packages": "pypi",
    }
    RELEASE_ONLY = frozenset(
        {
            "approve",
            "publish-images",
            "publish-packages",
            "verify",
            "move-latest",
            "attest-images",
            "attest-packages",
        }
    )
    # The job of the check "Release dry run", and the jobs whose results it reads.
    DRY_RUN_CHECK = "release-dry-run"
    DRY_RUN_JOBS = frozenset(
        {
            "version",
            "dependency-audit",
            "build-images",
            "test-images",
            "build-packages",
            "test-packages",
        }
    )

    @pytest.fixture
    def workflow(self) -> Workflow:
        return load(WORKFLOWS / "on_release.yml")

    @pytest.fixture
    def jobs(self, workflow: Workflow) -> dict[str, Job]:
        return jobs_of(workflow)

    def started(self, jobs: dict[str, Job], event_name: str, *, build: str) -> set[str]:
        """The jobs that start in a run where the version job's output build is as given.

        Every job that starts succeeds. As on GitHub, a job starts when its if: is true and, unless
        that calls always(), each job it needs started.
        """
        context: Map = {
            "github": {"event_name": event_name},
            "job": {"status": "success"},
            "needs": {"version": {"outputs": {"build": build}}},
        }

        def starts(job_id: str) -> bool:
            condition = text_of(jobs[job_id], "if")
            if condition and not truthy(evaluate(condition, context)):
                return False
            return "always()" in condition or all(starts(need) for need in needs_of(jobs[job_id]))

        return {job_id for job_id in jobs if starts(job_id)}

    @pytest.mark.parametrize("job_id", ["version", "build-packages", "test-packages"])
    def test_the_packages_are_built_and_tested_on_their_python(
        self, jobs: dict[str, Job], job_id: str
    ) -> None:
        assert setup_python_versions(jobs[job_id]) == [PACKAGES_PYTHON]

    def test_builds_the_wolfi_images_only(self, jobs: dict[str, Job]) -> None:
        legs = matrix_legs(jobs["build-images"])

        assert {(text_of(leg, "repository"), text_of(leg, "target")) for leg in legs} == (
            RELEASE_IMAGES
        )
        assert len(legs) == len(RELEASE_IMAGES)

    def test_publishes_every_image_it_builds(self, jobs: dict[str, Job]) -> None:
        legs = matrix_legs(jobs["publish-images"])

        assert {text_of(leg, "repository") for leg in legs} == {
            repository for repository, _ in RELEASE_IMAGES
        }

    def test_every_dry_run_path_names_files_of_the_repository(self) -> None:
        """A path that names no file never builds the dry run.

        A renamed file would leave the release untested on the pull request that changes it.
        """
        paths = release_paths()

        assert paths
        assert [path for path in paths if not any(ROOT.glob(path))] == []

    def test_every_image_of_both_platforms_passes_the_gate_before_any_is_published(
        self, jobs: dict[str, Job]
    ) -> None:
        (gate,) = image_gate_runs(jobs["test-images"])
        names = gate.split()

        for repository, _ in RELEASE_IMAGES:
            assert f"{repository}:test" in names
            assert f"{repository}:test-arm64" in names

    def test_the_gate_reads_the_cedar_agent_source_of_its_own_checkout(
        self, jobs: dict[str, Job]
    ) -> None:
        """The gate's own docker/cedar-agent/source.toml names the binary's Cargo.lock.

        The release builds its Cedar image from the checkout the gate runs in.
        """
        (gate,) = image_gate_runs(jobs["test-images"])

        assert "--cedar-source" not in shlex.split(gate)

    def test_a_dry_run_reads_no_secret_variable_or_environment(self, jobs: dict[str, Job]) -> None:
        """The jobs that a pull request runs, from a fork too, use nothing stored."""
        dry_run = self.started(jobs, "pull_request", build="true")

        assert dry_run == {*self.DRY_RUN_JOBS, self.DRY_RUN_CHECK}
        for job_id in sorted(dry_run):
            job = jobs[job_id]
            assert context_reads(job, "secrets") == [], job_id
            assert context_reads(job, "vars") == [], job_id
            assert "environment" not in job, job_id

    def test_a_dry_run_attaches_no_provenance(self, jobs: dict[str, Job]) -> None:
        (build,) = [
            map_of(step, "with")
            for step in steps_of(jobs["build-images"])
            if uses_of(step).startswith("docker/build-push-action@")
        ]

        assert text_of(build, "provenance").endswith("|| 'false' }}")
        assert "github.event_name == 'release'" in text_of(build, "provenance")

    @pytest.mark.parametrize("job_id", sorted(PUBLISH_JOBS))
    def test_publishes_on_a_release_only_after_every_test(
        self, jobs: dict[str, Job], job_id: str
    ) -> None:
        job = jobs[job_id]

        assert job["if"] == "github.event_name == 'release'"
        assert {"test-images", "test-packages"} <= set(needs_of(job))
        assert environment_name(job) == self.PUBLISH_JOBS[job_id]

    def test_publishes_the_packages_only_after_every_image(self, jobs: dict[str, Job]) -> None:
        """A failed image publish leaves PyPI untouched.

        A PyPI upload can be neither removed nor repeated, and an image push can be repeated.
        """
        assert "publish-images" in needs_of(jobs["publish-packages"])

    def test_a_person_approves_before_anything_is_published(self, jobs: dict[str, Job]) -> None:
        """One approval in the release environment, once every build passed, gates both publishes.

        A rejected approval publishes nothing; re-running failed publish jobs does not ask again.
        """
        approve = jobs["approve"]
        builds = {"build-images", "test-images", "build-packages", "test-packages"}

        assert environment_name(approve) == "release"
        assert builds | {"dependency-audit"} <= set(needs_of(approve))
        assert approve["permissions"] == {}
        for job_id in self.PUBLISH_JOBS:
            assert "approve" in needs_of(jobs[job_id]), job_id

    def test_publishes_the_archive_it_tested_without_rebuilding(self, jobs: dict[str, Job]) -> None:
        steps = steps_of(jobs["publish-images"])
        runs = "\n".join(run_of(step) for step in steps)

        assert "skopeo copy --all --preserve-digests" in runs
        assert '"oci-archive:$ARCHIVE" "docker://$REPOSITORY:$TAG"' in runs
        assert not any(uses_of(step).startswith("docker/build-push-action@") for step in steps)

    def test_only_the_approval_publish_verify_and_attest_jobs_skip_a_dry_run(
        self, jobs: dict[str, Job]
    ) -> None:
        release_only = {
            job_id
            for job_id, job in jobs.items()
            if job.get("if") == "github.event_name == 'release'"
        }

        assert release_only == self.RELEASE_ONLY

    def test_a_release_starts_every_job_but_the_dry_runs_check(self, jobs: dict[str, Job]) -> None:
        """No condition of the dry run holds back a release, and no job waits for its check."""
        assert self.started(jobs, "release", build="true") == set(jobs) - {self.DRY_RUN_CHECK}

    def test_a_pull_request_that_changes_no_file_of_the_release_builds_nothing(
        self, jobs: dict[str, Job]
    ) -> None:
        """Only the job that decides it and the check, which must report on it too, start."""
        assert self.started(jobs, "pull_request", build="false") == {"version", self.DRY_RUN_CHECK}

    @pytest.mark.parametrize(
        ("event_name", "changed", "builds"),
        [
            pytest.param("release", None, True, id="a release, which skips the script"),
            pytest.param("release", "false", True, id="a release, whatever the script says"),
            pytest.param("pull_request", "true", True, id="a pull request that changes a path"),
            pytest.param("pull_request", "false", False, id="a pull request that does not"),
            pytest.param("pull_request", None, False, id="a pull request without an answer"),
        ],
    )
    def test_a_release_always_builds_and_a_pull_request_when_the_script_says_so(
        self, jobs: dict[str, Job], event_name: str, changed: str | None, *, builds: bool
    ) -> None:
        output = text_of(map_of(jobs["version"], "outputs"), "build")
        context: Map = {
            "github": {"event_name": event_name},
            "steps": {"release_paths": {"outputs": {"changed": changed}}},
        }

        assert evaluate(output, context) is builds

    def test_the_version_job_asks_the_script_about_the_pull_requests_commits(
        self, jobs: dict[str, Job]
    ) -> None:
        steps = steps_of(jobs["version"])
        (paths,) = [step for step in steps if step.get("id") == "release_paths"]
        (checkout,) = [step for step in steps if uses_of(step).startswith("actions/checkout@")]

        assert paths["if"] == "github.event_name == 'pull_request'"
        assert paths["env"] == {
            "BASE": "${{ github.event.pull_request.base.sha }}",
            "HEAD": "${{ github.event.pull_request.head.sha }}",
        }
        assert run_of(paths) == f'{RELEASE_PATHS_SCRIPT} "$BASE" "$HEAD" >>"$GITHUB_OUTPUT"'
        assert map_of(checkout, "with")["fetch-depth"] == 0
        assert steps.index(checkout) < steps.index(paths)

    def test_the_dry_runs_check_reads_the_result_of_every_job_of_the_dry_run(
        self, jobs: dict[str, Job]
    ) -> None:
        """A job that is added to the dry run and not to the check's needs could fail unseen.

        The check runs whatever those jobs did: GitHub counts a skipped required check as passed.
        """
        check = jobs[self.DRY_RUN_CHECK]
        (step,) = steps_of(check)

        assert check["if"] == "always() && github.event_name == 'pull_request'"
        assert set(needs_of(check)) == self.DRY_RUN_JOBS
        assert set(jobs) - self.RELEASE_ONLY - {"notify", self.DRY_RUN_CHECK} == self.DRY_RUN_JOBS
        assert step["env"] == {
            "NEEDS": "${{ toJSON(needs) }}",
            "BUILD": "${{ needs.version.outputs.build }}",
        }

    def run_the_dry_runs_check(
        self, repo: ThrowawayRepo, *, build: str, others: str, **results: str
    ) -> ScriptRun:
        """Run the check's step on made-up results of the jobs it needs.

        Args:
            repo: The throwaway repository to run it in.
            build: The version job's output build.
            others: The result of every job but version, which succeeded.
            **results: The results that differ, by job id with _ for -.
        """
        workflow = load(WORKFLOWS / "on_release.yml")
        (step,) = steps_of(jobs_of(workflow)[self.DRY_RUN_CHECK])
        ended = dict.fromkeys(sorted(self.DRY_RUN_JOBS), others) | {"version": "success"}
        ended |= {job_id.replace("_", "-"): result for job_id, result in results.items()}
        assert set(ended) == self.DRY_RUN_JOBS, "a result of a job that the check does not need"
        needs = {job_id: {"result": result, "outputs": {}} for job_id, result in ended.items()}
        write_step(repo, workflow, step)
        return repo.run("run-step.sh", env={"NEEDS": json.dumps(needs), "BUILD": build})

    @pytest.mark.parametrize(("build", "others"), [("true", "success"), ("false", "skipped")])
    def test_the_dry_runs_check_passes_when_all_was_built_or_nothing_had_to_be(
        self, throwaway_repo: ThrowawayRepo, build: str, others: str
    ) -> None:
        result = self.run_the_dry_runs_check(throwaway_repo, build=build, others=others)

        assert result.returncode == 0, result.output
        assert "::error" not in result.output

    @pytest.mark.parametrize("job_id", sorted(DRY_RUN_JOBS))
    @pytest.mark.parametrize("ended", ["failure", "cancelled", "skipped"])
    def test_the_dry_runs_check_fails_when_a_job_of_the_dry_run_did_not_succeed(
        self, throwaway_repo: ThrowawayRepo, job_id: str, ended: str
    ) -> None:
        """Skipped too: a build that should have run and did not is not a dry run that passed."""
        result = self.run_the_dry_runs_check(
            throwaway_repo, build="true", others="success", **{job_id.replace("-", "_"): ended}
        )

        assert result.returncode == 1, result.output
        assert f"but: {job_id} {ended}\n" in result.output

    def test_the_dry_runs_check_names_every_job_that_did_not_succeed(
        self, throwaway_repo: ThrowawayRepo
    ) -> None:
        result = self.run_the_dry_runs_check(
            throwaway_repo,
            build="true",
            others="success",
            build_images="failure",
            test_images="skipped",
        )

        assert result.returncode == 1, result.output
        assert "but: build-images failure, test-images skipped\n" in result.output

    def test_the_dry_runs_check_fails_when_the_script_could_not_tell(
        self, throwaway_repo: ThrowawayRepo
    ) -> None:
        """The version job fails with its script, its output says false, and nothing is built."""
        result = self.run_the_dry_runs_check(
            throwaway_repo, build="false", others="skipped", version="failure"
        )

        assert result.returncode == 1, result.output
        assert "but: version failure\n" in result.output

    def test_the_dry_runs_check_fails_when_a_job_ran_that_should_not_have(
        self, throwaway_repo: ThrowawayRepo
    ) -> None:
        result = self.run_the_dry_runs_check(
            throwaway_repo, build="false", others="skipped", build_packages="success"
        )

        assert result.returncode == 1, result.output
        assert "but: build-packages success\n" in result.output

    @pytest.mark.parametrize("build", ["", "maybe"])
    @pytest.mark.parametrize("others", ["success", "skipped"])
    def test_the_dry_runs_check_fails_without_a_word_on_whether_to_build(
        self, throwaway_repo: ThrowawayRepo, build: str, others: str
    ) -> None:
        result = self.run_the_dry_runs_check(throwaway_repo, build=build, others=others)

        assert result.returncode == 1, result.output
        assert "the version job did not say whether to build" in result.output

    def test_release_images_carry_provenance_and_an_sbom(self, jobs: dict[str, Job]) -> None:
        (build,) = [
            map_of(step, "with")
            for step in steps_of(jobs["build-images"])
            if uses_of(step).startswith("docker/build-push-action@")
        ]

        assert build["provenance"] == (
            "${{ github.event_name == 'release' && 'mode=max,version=v1' || 'false' }}"
        )
        assert re.fullmatch(
            r"\$\{\{ github\.event_name == 'release' && 'generator=[^']+' \|\| 'false' \}\}",
            text_of(build, "sbom"),
        ), build["sbom"]

    def test_verifies_what_was_published(self, jobs: dict[str, Job]) -> None:
        job = jobs["verify"]
        runs = "\n".join(run_of(step) for step in steps_of(job))

        assert {"publish-images", "publish-packages"} <= set(needs_of(job))
        assert 'verify_release.py image "permitio/opal-$name@sha256:$digest"' in runs
        for _, target in RELEASE_IMAGES:
            assert target in runs
        assert "verify_release.py packages" in runs
        for project in PACKAGE_NAMES:
            assert f"--project {project}" in runs

    def test_verify_compares_pypi_with_the_files_publish_uploaded(
        self, jobs: dict[str, Job]
    ) -> None:
        """The files the packages' artifact holds are what the bytes on PyPI must match.

        That the download is build-packages' artifact is checked with every other download of a
        build's artifact, in test_release_artifacts.py.
        """
        job = jobs["verify"]
        (download,) = [
            map_of(step, "with")
            for step in steps_of(job)
            if uses_of(step).startswith("actions/download-artifact@")
            and "artifact-ids" in map_of(step, "with")
        ]
        (check,) = [step for step in steps_of(job) if "verify_release.py packages" in run_of(step)]

        assert map_of(check, "env")["PACKAGES"] == download["path"]
        assert '--built "$PACKAGES"' in run_of(check)

    def test_verify_waits_for_pypi_within_its_timeout(self, jobs: dict[str, Job]) -> None:
        """PyPI can answer 404, 429 or 5xx, or list part of the files, for a while after the upload.

        The packages check reads such a project again every 15 s for up to 10 minutes; the job's
        30 minutes leave time for the image checks before it and the last read after the wait.
        """
        job = jobs["verify"]
        (check,) = [step for step in steps_of(job) if "verify_release.py packages" in run_of(step)]

        assert "--wait 600 --interval 15" in run_of(check)
        assert job["timeout-minutes"] == 30

    def test_the_digest_each_image_was_pushed_as_reaches_verify(self, jobs: dict[str, Job]) -> None:
        (upload,) = [
            step
            for step in steps_of(jobs["publish-images"])
            if uses_of(step).startswith("actions/upload-artifact@")
        ]
        (download,) = [
            step
            for step in steps_of(jobs["verify"])
            if uses_of(step).startswith("actions/download-artifact@")
            and "pattern" in map_of(step, "with")
        ]

        assert map_of(upload, "with")["name"] == "digest-${{ matrix.name }}"
        assert map_of(download, "with")["pattern"] == "digest-*"

    def test_runs_as_a_dry_run_on_pull_requests(self, workflow: Workflow) -> None:
        # What decides the release's build, its gate and its scanners' versions.
        decides = [
            ".github/workflows/on_release.yml",
            ".github/scripts/image_gate.py",
            ".github/image-waivers.toml",
            ".github/binaries.lock",
            "docker/grype/Dockerfile",
            "docker/Dockerfile",
        ]

        assert set(triggers_of(workflow)) == {"release", "pull_request"}
        assert [name for name in decides if not builds_the_dry_run(name)] == []

    def test_every_workflow_script_builds_the_dry_run_and_its_tests_do_not(self) -> None:
        """A change to any script of .github/scripts runs the release's build on the pull request.

        Their tests run in tests.yml; a change to a test alone builds no release.
        """
        scripts = tracked(".github/scripts/*")
        top_level = [path for path in scripts if PurePosixPath(path).parent.name == "scripts"]
        tests = [path for path in scripts if "/tests/" in path]

        assert top_level
        assert tests
        assert [path for path in top_level if not builds_the_dry_run(path)] == []
        assert [path for path in tests if builds_the_dry_run(path)] == []

    def test_builds_with_the_tools_that_uv_lock_pins(self, jobs: dict[str, Job]) -> None:
        """No job of the release installs a tool by a name that PyPI resolves on the day.

        semver and packaging compute the version, run in the release group of uv.lock, and
        hatchling, the build backend that each package's pyproject.toml pins to the version
        uv.lock holds, writes the sdists and wheels that PyPI gets. test-packages is left out: it
        installs the built wheels as a user does, letting pip find their dependencies, and
        publishes nothing.
        """
        installs = {
            job_id: found
            for job_id, job in jobs.items()
            if job_id != "test-packages"
            and (
                found := [
                    command
                    for step in steps_of(job)
                    for command in commands(PIP_INSTALL, run_of(step))
                ]
            )
        }
        version = "\n".join(code_of(run_of(step)) for step in steps_of(jobs["version"]))
        build = "\n".join(code_of(run_of(step)) for step in steps_of(jobs["build-packages"]))
        hatchling = lock_versions()["hatchling"]

        assert installs == {}
        assert "uv run --locked --only-group release python semver2pypi.py" in version
        assert {"semver", "packaging"} <= set(group_pins("release"))
        assert "uv build" in build
        for package in PACKAGE_NAMES:
            build_system = map_of(toml(PACKAGES / package / "pyproject.toml"), "build-system")
            assert strs_of(build_system, "requires") == [f"hatchling=={hatchling}"], package
        assert {"uv.lock", "pyproject.toml"} <= set(release_paths())

    def test_builds_the_stamped_packages_from_the_frozen_lock(self, jobs: dict[str, Job]) -> None:
        """The packages are built after the job stamps the release version into them, with --frozen.

        The stamp sets each pyproject.toml's version from the release, but uv.lock records the
        workspace at 0.0.0, and uv run --locked refuses that mismatch. --frozen builds from the
        lock as it is, and uv still checks the hashes the lock records for the build tools.
        """
        steps = steps_of(jobs["build-packages"])
        stamps = [
            index
            for index, step in enumerate(steps)
            if "sed -i" in run_of(step) and "packages/*/pyproject.toml" in run_of(step)
        ]
        builds = [index for index, step in enumerate(steps) if "uv build" in run_of(step)]

        assert stamps
        assert builds
        assert max(stamps) < min(builds)
        for index in builds:
            code = code_of(run_of(steps[index]))
            assert "uv run --frozen --only-group release uv build" in code
            assert "--locked" not in code

    def test_checks_what_the_packages_will_publish_before_it_keeps_them(
        self, jobs: dict[str, Job]
    ) -> None:
        """check_dist.py fails the build of a dist that must not reach PyPI.

        A wheel or an sdist that carries a test, a conftest.py, a certificate, key or .env file,
        or a file outside its package fails the build, so neither the dry run nor the release
        hands such a dist to test-packages and PyPI.
        """
        steps = steps_of(jobs["build-packages"])
        runs = [code_of(run_of(step)) for step in steps]
        (build,) = [index for index, run in enumerate(runs) if "uv build" in run]
        (check,) = [
            index for index, run in enumerate(runs) if ".github/scripts/check_dist.py" in run
        ]
        (keep,) = [
            index
            for index, step in enumerate(steps)
            if uses_of(step).startswith("actions/upload-artifact@")
        ]

        assert build < check < keep
        assert "if" not in steps[check]
        assert map_of(steps[keep], "with")["path"] == "packages/opal-*/dist/"
        assert ".github/scripts/check_dist.py packages/opal-*/dist/*" in runs[check]
        assert builds_the_dry_run(".github/scripts/check_dist.py")

    def test_only_the_pypi_environment_publishes_to_pypi(self, jobs: dict[str, Job]) -> None:
        publishers = {
            job_id
            for job_id, job in jobs.items()
            if any(
                uses_of(step).startswith("pypa/gh-action-pypi-publish@") for step in steps_of(job)
            )
        }

        assert publishers == {"publish-packages"}
        assert environment_name(jobs["publish-packages"]) == "pypi"

    def test_publishes_to_pypi_with_trusted_publishing(self, jobs: dict[str, Job]) -> None:
        """An OIDC token of the pypi environment, never a stored PyPI token."""
        job = jobs["publish-packages"]
        publish_steps = [
            step
            for step in steps_of(job)
            if uses_of(step).startswith("pypa/gh-action-pypi-publish@")
        ]

        assert map_of(job, "permissions")["id-token"] == "write"
        assert publish_steps
        for step in publish_steps:
            assert "password" not in map_of(step, "with")
        text = (WORKFLOWS / "on_release.yml").read_text()
        assert "PYPI_TOKEN" not in text
        assert "use-trusted-publishing" not in text

    def test_the_pypi_token_job_runs_nothing_but_the_publish_action(
        self, jobs: dict[str, Job]
    ) -> None:
        """Every step of a job with id-token: write can mint the token PyPI accepts."""
        job = jobs["publish-packages"]

        assert job["permissions"] == {"id-token": "write"}
        for step in steps_of(job):
            assert "run" not in step, step
            assert uses_of(step).startswith(
                ("actions/download-artifact@", "pypa/gh-action-pypi-publish@")
            ), step

    def test_changes_nothing_on_the_published_release(self, jobs: dict[str, Job]) -> None:
        """No job writes to the release once it is published.

        The workflow starts once the release is published, and GitHub refuses an asset added to
        an immutable release after that. The packages are on PyPI, each file with its
        attestation.
        """
        for job_id, job in jobs.items():
            assert map_of(job, "permissions").get("contents") != "write", job_id
            assert "upload_url" not in yaml.safe_dump(job), job_id

    def test_the_example_stack_fails_the_release_when_opa_lacks_the_data(
        self, jobs: dict[str, Job]
    ) -> None:
        """The release fails when OPA never gets the example stack's data.

        jq without -e exits 0 when it prints false, and curl without -f on an HTTP error, so a
        pipe into jq passes whatever OPA holds. The script fails when the data never comes, and a
        change to it runs the dry run.
        """
        runs = [run_of(step) for step in steps_of(jobs["test-images"])]
        (stack_up,) = [
            index for index, run in enumerate(runs) if "docker compose" in run and "up -d" in run
        ]

        assert EXAMPLE_STACK_CHECK in runs
        assert runs.index(EXAMPLE_STACK_CHECK) > stack_up
        assert not any("jq '.result" in run for run in runs)
        assert builds_the_dry_run(EXAMPLE_STACK_CHECK)


def test_nothing_the_repository_installs_is_an_upload_tool() -> None:
    """Nothing in the repository runs twine: no package of uv.lock is twine."""
    assert "twine" not in lock_versions()


def test_no_workflow_reads_a_stored_docker_hub_credential() -> None:
    """Docker Hub tokens come from OIDC only; builds and scans pull anonymously."""
    for path in WORKFLOW_FILES:
        assert "DOCKERHUB_TOKEN" not in path.read_text(), path.name
        assert "DOCKERHUB_USERNAME" not in path.read_text(), path.name


def test_only_the_image_publish_jobs_log_in_to_docker_hub_and_through_oidc() -> None:
    logins = [
        (workflow, job_id, step)
        for workflow, job_id, job in all_jobs()
        for step in steps_of(job)
        if uses_of(step).startswith("docker/login-action@")
    ]

    assert {(workflow, job_id) for workflow, job_id, _ in logins} == {
        ("on_release.yml", "publish-images"),
        ("on_release.yml", "move-latest"),
        ("rebuild_images.yml", "publish"),
    }
    for _, _, login in logins:
        inputs = map_of(login, "with")
        assert "password" not in inputs
        assert inputs["username"] == "${{ vars.DOCKERHUB_ORGANIZATION }}"
        assert map_of(login, "env")["DOCKERHUB_OIDC_CONNECTIONID"] == (
            "${{ vars.DOCKERHUB_OIDC_CONNECTIONID }}"
        )


class Notice(NamedTuple):
    """A workflow's notify job, which posts the run's result to Slack.

    Attributes:
        condition: Its if:.
        environment: The environment that holds its webhook, or None for the repository's secret.
        message: The message of permitio/actions/slack-notify that it posts.
    """

    condition: str
    environment: str | None
    message: str


# The notify job of each workflow that has one. always(), not !cancelled(): the job runs after a
# needed job failed, and in a cancelled run too, which it reports as well. The release's notice
# runs in release-notify: a release runs on its tag, and release-notify holds only the webhook and
# admits the release tags.
NOTICES = {
    "tests.yml": Notice(
        condition=(
            "${{ always() && github.event_name == 'push' && github.ref == 'refs/heads/master'"
            " && needs.ci.result != 'success' }}"
        ),
        environment=None,
        message="checks",
    ),
    "on_release.yml": Notice(
        condition="${{ always() && github.event_name == 'release' }}",
        environment="release-notify",
        message="release",
    ),
    "rebuild_images.yml": Notice(
        condition=(
            "${{ always() && !inputs.dry-run"
            " && (contains(needs.*.result, 'failure') || contains(needs.*.result, 'cancelled'))"
            " }}"
        ),
        environment=None,
        message="checks",
    ),
}


def slack_posts(job: Job) -> list[Step]:
    """The steps of a job that post to Slack with permitio/actions/slack-notify."""
    return [
        step for step in steps_of(job) if uses_of(step).startswith("permitio/actions/slack-notify@")
    ]


def notify_run(
    event_name: str, result: str, *, ref: str = "refs/heads/master", dry_run: bool = False
) -> Map:
    """The contexts of a notify job's if: a run of an event whose needed jobs ended in result."""
    return {
        "github": {"event_name": event_name, "ref": ref},
        "inputs": {"dry-run": dry_run},
        "needs": {"ci": {"result": result}, "build": {"result": result}},
    }


def test_finds_every_notify_job() -> None:
    found = {workflow for workflow, job_id, _ in all_jobs() if job_id == "notify"}

    assert found == set(NOTICES)


@pytest.mark.parametrize(("file_name", "notice"), NOTICES.items())
def test_every_notify_job_posts_with_the_slack_webhook(file_name: str, notice: Notice) -> None:
    jobs = workflow_jobs(file_name)
    notify = jobs["notify"]
    (post,) = slack_posts(notify)
    inputs = map_of(post, "with")
    # tests.yml: the required check's job; the release and the rebuild: every job but the check of
    # the release's dry run, which a release skips.
    needs = {"ci"} if file_name == "tests.yml" else set(jobs) - {"notify", "release-dry-run"}

    assert notify["if"] == notice.condition
    assert environment_name(notify) == notice.environment
    assert notify["permissions"] == {}
    assert inputs["message"] == notice.message
    assert inputs["needs"] == "${{ toJSON(needs) }}"
    assert inputs["webhook-url"] == "${{ secrets.PERMITIO_RND_SLACK_WEBHOOK_URL }}"
    assert set(context_reads(notify, "secrets")) == {"PERMITIO_RND_SLACK_WEBHOOK_URL"}
    assert set(needs_of(notify)) == needs


@pytest.mark.parametrize(
    ("file_name", "context", "runs"),
    [
        pytest.param("tests.yml", notify_run("push", "failure"), True, id="a failed CI on master"),
        pytest.param(
            "tests.yml", notify_run("push", "cancelled"), True, id="a cancelled CI on master"
        ),
        pytest.param("tests.yml", notify_run("push", "success"), False, id="a passed CI"),
        pytest.param(
            "tests.yml",
            notify_run("push", "failure", ref="refs/heads/release/0.10"),
            False,
            id="a failed CI on a release branch",
        ),
        pytest.param(
            "tests.yml", notify_run("pull_request", "failure"), False, id="a failed pull request"
        ),
        pytest.param(
            "on_release.yml", notify_run("release", "failure"), True, id="a failed release"
        ),
        pytest.param(
            "on_release.yml", notify_run("release", "success"), True, id="a published release"
        ),
        pytest.param(
            "on_release.yml",
            notify_run("pull_request", "failure"),
            False,
            id="a failed dry run of the release",
        ),
        pytest.param(
            "rebuild_images.yml", notify_run("schedule", "failure"), True, id="a failed rebuild"
        ),
        pytest.param(
            "rebuild_images.yml",
            notify_run("schedule", "cancelled"),
            True,
            id="a cancelled rebuild",
        ),
        pytest.param(
            "rebuild_images.yml", notify_run("schedule", "success"), False, id="a rebuild"
        ),
        pytest.param(
            "rebuild_images.yml",
            notify_run("workflow_dispatch", "failure", dry_run=True),
            False,
            id="a failed dry run of the rebuild",
        ),
    ],
)
def test_a_failed_gate_on_master_or_a_failed_release_reaches_slack(
    file_name: str, context: Map, *, runs: bool
) -> None:
    condition = text_of(workflow_jobs(file_name)["notify"], "if")

    assert truthy(evaluate(condition, context)) is runs


def test_the_release_notice_alone_runs_in_the_release_notify_environment() -> None:
    """release-notify holds the webhook only, and only the release's notice uses it.

    Whoever can push a tag can run a workflow in an environment that admits tags. No job of the
    release, which runs on its tag, asks for security-scan, which admits master only.
    """
    users = {
        (workflow, job_id)
        for workflow, job_id, job in all_jobs()
        if environment_name(job) == "release-notify"
    }
    release = workflow_jobs("on_release.yml")
    secrets_read = context_reads(release["notify"], "secrets")

    assert users == {("on_release.yml", "notify")}
    assert set(secrets_read) == {"PERMITIO_RND_SLACK_WEBHOOK_URL"}
    assert [
        job_id for job_id, job in release.items() if environment_name(job) == "security-scan"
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


def codeowners_match(pattern: str, path: str) -> bool:
    """Whether a pattern of .github/CODEOWNERS matches a path from the repository root.

    The forms that the file uses: * for every file, a directory from the root (/name/) for every
    file under it, and a path from the root whose * matches within one name.
    """
    if pattern == "*":
        return True
    anchored = pattern.removeprefix("/")
    if anchored.endswith("/"):
        return path.startswith(anchored)
    return PurePosixPath(path).full_match(anchored)


def test_codeowners_cover_the_repository_and_hold_github_tighter() -> None:
    """The catch-all comes first, since the last matching rule wins.

    The CI and release automation has a narrower set of owners than the rest.
    """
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
        "uv.lock",
        "pyproject.toml",
        *(f"packages/{name}/pyproject.toml" for name in PACKAGE_NAMES),
    ],
)
def test_the_ci_files_kept_out_of_github_have_its_owners(path: str) -> None:
    """The files that decide what CI installs and runs are held by the owners of .github.

    Dependabot cannot update a file under .github/
    (test_only_the_actions_entry_of_dependabot_reads_under_github), so the Grype pin, uv.lock and
    the pyproject.toml files it is resolved from, which the images, the test images and every CI
    job install from, live outside it. The last matching rule wins.
    """
    rules = codeowners_rules()
    owners = []
    for pattern, found in rules:
        if codeowners_match(pattern, path):
            owners = found

    assert (ROOT / path).is_file()
    assert owners == dict(rules)["/.github/"]


@pytest.mark.parametrize(
    ("pattern", "path", "matches"),
    [
        ("*", "a/b.py", True),
        ("/.github/", ".github/workflows/tests.yml", True),
        ("/.github/", "docs/.github/x", False),
        ("/uv.lock", "uv.lock", True),
        ("/uv.lock", "packages/uv.lock", False),
        ("/packages/*/pyproject.toml", "packages/opal-server/pyproject.toml", True),
        ("/packages/*/pyproject.toml", "packages/a/b/pyproject.toml", False),
    ],
)
def test_codeowners_match_reads_the_patterns_as_github_does(
    pattern: str, path: str, *, matches: bool
) -> None:
    assert codeowners_match(pattern, path) is matches


class TestRebuild:
    """rebuild_images.yml: the latest GA release's images with their Wolfi packages upgraded.

    The rebuild takes the release's build, gate, publish and verify path.
    """

    @pytest.fixture
    def workflow(self) -> Workflow:
        return load(WORKFLOWS / "rebuild_images.yml")

    @pytest.fixture
    def jobs(self, workflow: Workflow) -> dict[str, Job]:
        return jobs_of(workflow)

    def test_runs_weekly_and_by_hand(self, workflow: Workflow) -> None:
        triggers = triggers_of(workflow)

        assert set(triggers) == {"schedule", "workflow_dispatch"}
        assert set(map_of(map_of(triggers, "workflow_dispatch"), "inputs")) == {"tag", "dry-run"}

    def test_builds_an_overlay_of_the_release_image_with_attestations(
        self, jobs: dict[str, Job]
    ) -> None:
        (build,) = [
            map_of(step, "with")
            for step in steps_of(jobs["build"])
            if uses_of(step).startswith("docker/build-push-action@")
        ]

        assert build["file"] == ".github/rebuild/Dockerfile"
        assert build["target"] == "rebuild"
        assert build["no-cache"] is True
        assert build["provenance"] == "mode=max,version=v1"
        assert text_of(build, "sbom").startswith("generator="), build["sbom"]
        assert build["platforms"] == "linux/amd64,linux/arm64"

    @pytest.mark.parametrize("job_id", ["build", "publish"])
    def test_covers_every_image_the_release_publishes(
        self, jobs: dict[str, Job], job_id: str
    ) -> None:
        legs = matrix_legs(jobs[job_id])

        assert {text_of(leg, "repository") for leg in legs} == {
            repository for repository, _ in RELEASE_IMAGES
        }
        assert len(legs) == len(RELEASE_IMAGES)

    def test_every_image_of_both_platforms_passes_the_gate_before_any_is_published(
        self, jobs: dict[str, Job]
    ) -> None:
        (gate,) = image_gate_runs(jobs["test"])
        names = gate.split()

        for repository, _ in RELEASE_IMAGES:
            assert f"{repository}:test" in names
            assert f"{repository}:test-arm64" in names
        assert "test" in needs_of(jobs["publish"])

    def test_the_gate_scans_the_cargo_lock_of_the_release_it_rebuilds(
        self, jobs: dict[str, Job]
    ) -> None:
        """The gate reads the cedar-agent source of the release's checkout, not of this workflow's.

        The overlay keeps the release's cedar-agent binary, so the Cargo.lock it scans is the one
        that binary was built from. Every release that is rebuilt (0.10.0 on) has that file.
        """
        steps = steps_of(jobs["test"])
        (release,) = [
            step
            for step in steps
            if uses_of(step).startswith("actions/checkout@")
            and map_of(step, "with").get("ref") == "${{ needs.resolve.outputs.tag }}"
        ]
        (gate,) = [step for step in steps if "image_gate.py" in run_of(step)]
        arguments = shlex.split(run_of(gate))
        source = Path("docker", "cedar-agent", "source.toml")

        assert (ROOT / source).is_file()
        assert "working-directory" not in gate
        assert "--cedar-source" in arguments, run_of(gate)
        assert arguments[arguments.index("--cedar-source") + 1] == str(
            Path(text_of(map_of(release, "with"), "path"), source)
        )

    def test_publishes_like_the_release_never_at_the_same_time(self, jobs: dict[str, Job]) -> None:
        release = workflow_jobs("on_release.yml")["publish-images"]
        publish = jobs["publish"]
        runs = "\n".join(run_of(step) for step in steps_of(publish))

        assert publish["if"] == "${{ !inputs.dry-run }}"
        assert environment_name(publish) == "docker-hub"
        assert publish["concurrency"] == release["concurrency"]
        assert map_of(publish, "concurrency")["cancel-in-progress"] is False
        assert 'for tag in "$TAG-$DATE" "$TAG" latest; do' in runs
        assert "skopeo copy --all --preserve-digests" in runs

    def test_verifies_what_it_published(self, jobs: dict[str, Job]) -> None:
        runs = "\n".join(run_of(step) for step in steps_of(jobs["verify"]))
        (upload,) = [
            step
            for step in steps_of(jobs["publish"])
            if uses_of(step).startswith("actions/upload-artifact@")
        ]

        assert "publish" in needs_of(jobs["verify"])
        assert 'verify_release.py image "permitio/opal-$name@sha256:$digest"' in runs
        assert "--target rebuild" in runs
        assert map_of(upload, "with")["name"] == "digest-${{ matrix.name }}"

    def test_the_example_stack_fails_the_rebuild_when_opa_lacks_the_data(
        self, jobs: dict[str, Job]
    ) -> None:
        """As in on_release.yml, with the script from the workflow's own checkout.

        The stack runs from the release's checkout, which may predate the script.
        """
        steps = steps_of(jobs["test"])
        runs = [run_of(step) for step in steps]
        (stack_up,) = [
            index for index, run in enumerate(runs) if "docker compose" in run and "up -d" in run
        ]

        assert EXAMPLE_STACK_CHECK in runs
        check = runs.index(EXAMPLE_STACK_CHECK)
        assert check > stack_up
        assert "working-directory" not in steps[check]
        assert not any("jq '.result" in run for run in runs)


def test_the_overlay_keeps_the_release_and_labels_it() -> None:
    dockerfile = (WORKFLOWS.parent / "rebuild" / "Dockerfile").read_text()

    assert "FROM ${RELEASE_IMAGE} AS rebuild" in dockerfile
    assert (
        "RUN sed -i -E 's/[<>~=].*//' /etc/apk/world && apk upgrade --no-cache && \\\n"
        "  python /opal/check_trust_store.py\n"
    ) in dockerfile
    assert 'LABEL ac.opal.rebuilt-from="${RELEASE_IMAGE}"' in dockerfile
    assert dockerfile.rstrip().endswith("USER opal")


@pytest.mark.parametrize("file_name", ["on_release.yml", "rebuild_images.yml"])
def test_the_release_and_the_rebuild_name_only_the_published_images(file_name: str) -> None:
    """An image the release no longer publishes is gone from every job.

    No matrix leg builds, gates or pushes it, and no loop loads, checks or verifies it. The weekly
    rebuild would otherwise look for a release image that the latest release never pushed.
    """
    text = (WORKFLOWS / file_name).read_text()
    repositories = {repository for repository, _ in RELEASE_IMAGES}
    names = {repository.removeprefix("permitio/opal-") for repository in repositories}

    assert set(IMAGE_REPOSITORY.findall(text)) == repositories
    loops = IMAGE_NAME_LOOP.findall(text)
    assert loops
    for loop in loops:
        assert sorted(loop.split()) == sorted(names)


# A token of a GitHub Actions expression: a string literal, a number, an operator, a parenthesis
# or a comma, or a name. A name is a function, true, false or null, or a property of a context,
# such as github.event_name, needs.*.result or inputs.dry-run.
_TOKEN = re.compile(
    r"\s*(?:(?P<string>'(?:[^']|'')*')"
    r"|(?P<number>\d+(?:\.\d+)?)"
    r"|(?P<operator>==|!=|&&|\|\||!|\(|\)|,)"
    r"|(?P<name>[A-Za-z_][\w-]*(?:\.(?:[A-Za-z_][\w-]*|\*))*))"
)
_LITERALS: dict[str, Data] = {"true": True, "false": False, "null": None}


class _Token(NamedTuple):
    kind: str
    text: str


def _tokens(expression: str) -> list[_Token]:
    """The tokens of an expression.

    Raises:
        ValueError: The expression holds a character outside the subset, such as the [ of an
            index.
    """
    tokens = []
    position = 0
    end = len(expression.rstrip())
    while position < end:
        found = _TOKEN.match(expression, position)
        if found is None or found.lastgroup is None:
            msg = f"unsupported syntax at {expression[position:]!r} in {expression!r}"
            raise ValueError(msg)
        tokens.append(_Token(found.lastgroup, str(found[found.lastgroup])))
        position = found.end()
    return tokens


def _lookup(value: Data, keys: list[str]) -> Data:
    """A property of a context, with GitHub's .* filter; a missing property is null.

    The filter takes the items of a list or the values of a mapping, such as needs.*.result.
    """
    for index, key in enumerate(keys):
        if key == "*":
            if isinstance(value, dict):
                items = list(value.values())
            elif isinstance(value, list):
                items = value
            else:
                items = []
            return [_lookup(item, keys[index + 1 :]) for item in items]
        value = value.get(key) if isinstance(value, dict) else None
    return value


def truthy(value: Data) -> bool:
    """GitHub's truthiness: false, null, 0 and the empty string are false, everything else true."""
    return value not in (None, False, 0, "")


class _Expression:
    """One GitHub Actions expression, parsed and evaluated on a context as it is read.

    The grammar, loosest first: || and && between comparisons; == and != between unary values;
    ! before a value; and a parenthesised expression, a literal, a function call or a property.
    && and || give one of their operands, as GitHub's do.
    """

    def __init__(self, expression: str, context: Map) -> None:
        self.expression = expression
        self.context = context
        self.tokens = _tokens(expression)
        self.position = 0

    def value(self) -> Data:
        result = self._or()
        if self.position < len(self.tokens):
            self._fail("an operator or the end")
        return result

    def _fail(self, expected: str) -> NoReturn:
        rest = " ".join(token.text for token in self.tokens[self.position :]) or "the end"
        msg = f"expected {expected} at {rest!r} in {self.expression!r}"
        raise ValueError(msg)

    def _next_is(self, *texts: str) -> bool:
        return self.position < len(self.tokens) and self.tokens[self.position].text in texts

    def _take(self) -> _Token:
        if self.position == len(self.tokens):
            self._fail("a value")
        self.position += 1
        return self.tokens[self.position - 1]

    def _expect(self, text: str) -> None:
        if not self._next_is(text):
            self._fail(repr(text))
        self.position += 1

    def _or(self) -> Data:
        left = self._and()
        while self._next_is("||"):
            self.position += 1
            right = self._and()
            left = left if truthy(left) else right
        return left

    def _and(self) -> Data:
        left = self._comparison()
        while self._next_is("&&"):
            self.position += 1
            right = self._comparison()
            left = right if truthy(left) else left
        return left

    def _comparison(self) -> Data:
        left = self._unary()
        while self._next_is("==", "!="):
            equal = self._take().text == "=="
            right = self._unary()
            left = (left == right) is equal
        return left

    def _unary(self) -> Data:
        if self._next_is("!"):
            self.position += 1
            return not truthy(self._unary())
        return self._primary()

    def _primary(self) -> Data:
        token = self._take()
        if token.text == "(":
            inner = self._or()
            self._expect(")")
            return inner
        if token.kind == "string":
            return token.text[1:-1].replace("''", "'")
        if token.kind == "number":
            return float(token.text)
        if token.kind != "name":
            self.position -= 1
            self._fail("a value")
        if self._next_is("("):
            return self._call(token.text)
        if token.text in _LITERALS:
            return _LITERALS[token.text]
        return _lookup(self.context, token.text.split("."))

    def _call(self, name: str) -> Data:
        """A call of contains(), always(), success() or cancelled().

        success() and cancelled() read job.status from the context.
        """
        self._expect("(")
        arguments: list[Data] = []
        while not self._next_is(")"):
            if arguments:
                self._expect(",")
            arguments.append(self._or())
        self._expect(")")
        status = _lookup(self.context, ["job", "status"])
        match name, arguments:
            case "always", []:
                return True
            case "success", []:
                return status == "success"
            case "cancelled", []:
                return status == "cancelled"
            case "contains", [str() as text, str() as part]:
                return part in text
            case "contains", [list() as items, item]:
                return item in items
            case _:
                count = len(arguments)
                msg = f"{name}() with {count} arguments is outside the subset: {self.expression!r}"
                raise ValueError(msg)


def evaluate(expression: str, context: Map) -> Data:
    """The value of a GitHub Actions expression, for the subset that the workflows' conditions use.

    Properties, string and number literals, true, false and null, ==, !=, !, &&, ||,
    parentheses, contains(), always(), success() and cancelled(). A value that is one ${{ }} is
    its expression's value, and a value with other text around its ${{ }} parts is a string.

    Raises:
        ValueError: The expression uses syntax or a function outside the subset.
    """
    whole = re.fullmatch(r"\s*\$\{\{(.*?)\}\}\s*", expression, flags=re.DOTALL)
    if whole and "${{" not in whole[1]:
        return evaluate(str(whole[1]), context)
    if "${{" in expression:
        parts = re.split(r"\$\{\{(.*?)\}\}", expression, flags=re.DOTALL)
        return "".join(
            str(evaluate(part, context)) if index % 2 else part for index, part in enumerate(parts)
        )
    return _Expression(expression, context).value()


@pytest.mark.parametrize(
    "expression",
    [
        "needs.build.outputs[matrix.name]",
        "toJSON(needs)",
        "contains(needs.*.result)",
        "(github.event_name == 'push'",
        "github.event_name == 'push' 'release'",
        "github.event_name ==",
    ],
)
def test_evaluate_refuses_an_expression_outside_its_subset(expression: str) -> None:
    """A condition it cannot read fails the test that evaluates it, never reads as false."""
    with pytest.raises(ValueError, match=r"unsupported syntax|expected|outside the subset"):
        evaluate(expression, {"github": {"event_name": "push"}})


def mutation_event(
    event_name: str, action: str = "", labels: Sequence[str] = (), label: str = ""
) -> Map:
    """The github context of a run of mutation.yml: on pull request 7 for a pull_request event."""
    pull_request = event_name == "pull_request"
    event: Map = {}
    if pull_request:
        names: list[Data] = [{"name": name} for name in labels]
        event = {"action": action, "pull_request": {"labels": names}}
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
    """mutation.yml: the capped gate on a pull request's lines, and the weekly full run.

    The gate runs on a pull request that carries the label "mutation".
    """

    @pytest.fixture
    def workflow(self) -> Workflow:
        return load(WORKFLOWS / "mutation.yml")

    def test_runs_on_pull_requests_that_change_package_code_and_weekly(
        self, workflow: Workflow
    ) -> None:
        triggers = triggers_of(workflow)
        pull_request = map_of(triggers, "pull_request")

        assert set(triggers) == {"pull_request", "schedule", "workflow_dispatch"}
        assert pull_request["paths"] == ["packages/**/*.py"]
        assert set(strs_of(pull_request, "types")) == {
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
            pytest.param(mutation_event("schedule"), True, "Mutation-1234", id="weekly"),
            pytest.param(mutation_event("workflow_dispatch"), True, "Mutation-1234", id="by hand"),
        ],
    )
    def test_a_pull_request_runs_only_with_the_label_and_another_label_cancels_nothing(
        self, workflow: Workflow, context: Map, group: str, *, runs: bool
    ) -> None:
        concurrency = map_of(workflow, "concurrency")
        pull_request = as_map(context["github"])["event_name"] == "pull_request"

        assert truthy(evaluate(text_of(jobs_of(workflow)["mutation"], "if"), context)) is runs
        assert evaluate(text_of(concurrency, "group"), context) == group
        assert evaluate(text_of(concurrency, "cancel-in-progress"), context) is pull_request

    def test_the_full_run_reports_with_the_scripts_own_exit_code(self, workflow: Workflow) -> None:
        (step,) = [
            step
            for step in steps_of(jobs_of(workflow)["mutation"])
            if step.get("if") == "github.event_name != 'pull_request'"
        ]

        assert step["run"] == (
            '.github/scripts/mutation_gate.py --full --summary "$GITHUB_STEP_SUMMARY"'
        )

    @pytest.mark.parametrize(
        ("gate_exit", "step_exit"), [(0, 0), (1, 1), (2, 2), (3, 0), (143, 143)]
    )
    def test_a_pull_request_step_passes_an_inconclusive_gate_with_a_warning(
        self, workflow: Workflow, throwaway_repo: ThrowawayRepo, gate_exit: int, step_exit: int
    ) -> None:
        """The step runs the gate on the pull request's base.

        Exit 3, inconclusive, passes the step with a warning annotation, and every other exit code
        is the step's own.
        """
        (step,) = [
            step
            for step in steps_of(jobs_of(workflow)["mutation"])
            if step.get("if") == "github.event_name == 'pull_request'"
        ]
        assert step["env"] == {"BASE": "${{ github.event.pull_request.base.sha }}"}
        throwaway_repo.write(
            ".github/scripts/mutation_gate.py",
            f'#!/usr/bin/env bash\necho "gate: $*"\nexit {gate_exit}\n',
            executable=True,
        )
        write_step(throwaway_repo, workflow, step)

        result = throwaway_repo.run(
            "run-step.sh", env={"BASE": "abc123", "GITHUB_STEP_SUMMARY": "summary.md"}
        )

        assert result.returncode == step_exit, result.output
        assert "gate: --base abc123 --summary summary.md" in result.stdout
        warnings = [line for line in result.stdout.splitlines() if line.startswith("::warning")]
        if gate_exit == 3:
            assert warnings == [
                (
                    "::warning title=Mutation testing inconclusive::The budget left more than a "
                    "quarter of the sampled mutants not run, so the score is no verdict. The job "
                    "summary says how many ran."
                )
            ]
        else:
            assert warnings == []

    def test_runs_with_the_coverage_tools_the_script_tests_run_with(self) -> None:
        """mutation_gate.py's tests run with the pytest-cov and coverage that the job runs.

        The job installs the workspace with uv sync --locked, whose default group is dev, and the
        workflow scripts' tests run with uv run --locked in the same group, which pins both.
        """
        mutation = workflow_jobs("mutation.yml")["mutation"]
        (sync,) = [
            command
            for step in steps_of(mutation)
            for command in commands(UV_LOCK_COMMAND, code_of(run_of(step)))
        ]
        (script_tests,) = [
            run_of(step)
            for step in steps_of(workflow_jobs("tests.yml")["pre-commit"])
            if text_of(step, "name") == "Test the workflow scripts"
        ]

        assert sync == "uv sync --locked"
        assert script_tests.startswith("uv run --locked pytest ")
        assert {"coverage", "pytest-cov"} <= set(group_pins("dev"))

    def test_installs_the_opa_the_unit_tests_use(self, workflow: Workflow) -> None:
        """Without it the inline-OPA tests skip, and their lines look uncovered."""
        tests = workflow_jobs("tests.yml")["build"]
        mutation = jobs_of(workflow)["mutation"]

        def opa(job: Job) -> Step:
            (step,) = [s for s in steps_of(job) if text_of(s, "name").startswith("Install OPA")]
            return step

        assert opa(mutation)["run"] == opa(tests)["run"]
        assert opa(mutation).get("env") == opa(tests).get("env")


def lock_entry(name: str) -> dict[str, str]:
    """The keys of the [name] entry of .github/binaries.lock."""
    keys: dict[str, str] = {}
    block = ""
    for line in (ROOT / ".github" / "binaries.lock").read_text().splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        if text.startswith("["):
            block = text.strip("[]")
        elif block == name:
            key, value = text.split("=", 1)
            keys[key.strip()] = value.strip()
    assert keys, f".github/binaries.lock has no [{name}] entry"
    return keys


@pytest.mark.parametrize("file_name", ["tests.yml", "mutation.yml"])
def test_ci_tests_on_the_opa_the_client_image_ships(file_name: str) -> None:
    """The OPA that the unit tests run OPAL's argv against is the client image's.

    The client image copies in docker/Dockerfile's opa_tag: the workflow installs the version
    .github/binaries.lock pins, with its sha256 checked, through fetch-tool.sh.
    """
    dockerfile = (ROOT / "docker" / "Dockerfile").read_text()
    (shipped,) = re.findall(r"^ARG opa_tag=(\S+)-static$", dockerfile, re.MULTILINE)
    installs = [
        code_of(run_of(step))
        for job in workflow_jobs(file_name).values()
        for step in steps_of(job)
        if text_of(step, "name").startswith("Install OPA")
    ]

    assert len(installs) == 1
    assert "opa=$(.github/scripts/fetch-tool.sh opa)" in installs[0]
    assert lock_entry("opa")["version"] == shipped


def security_event(schedule: str = "", mode: str = "") -> Map:
    """The contexts of a run of security.yml: a scheduled run on its cron, or a manual run."""
    if schedule:
        return {"github": {"event_name": "schedule", "event": {"schedule": schedule}}}
    return {
        "github": {"event_name": "workflow_dispatch", "event": {}},
        "inputs": {"mode": mode},
    }


def step_env(step: Step, context: Map) -> dict[str, str]:
    """A step's env as the runner sets it for a run.

    Each expression's value, and an empty value for the secrets and the step outputs, which the
    test does not have.
    """
    env: dict[str, str] = {}
    for name, value in map_of(step, "env").items():
        text = str(value)
        if re.search(r"\b(?:secrets|steps)\.", text):
            env[name] = ""
        elif "${{" in text:
            env[name] = str(evaluate(text, context))
        else:
            env[name] = text
    return env


class TestSecurityScan:
    """security.yml's security-scan job: twice a week and in the security mode."""

    @pytest.fixture
    def workflow(self) -> Workflow:
        return load(WORKFLOWS / "security.yml")

    @pytest.mark.parametrize(
        "context",
        [
            pytest.param(security_event(schedule="23 4 * * 1,4"), id="twice a week"),
            pytest.param(security_event(mode="security"), id="by hand"),
        ],
    )
    def test_every_run_has_trufflehog_verify_the_history(
        self, workflow: Workflow, throwaway_repo: ThrowawayRepo, context: Map
    ) -> None:
        """The scheduled runs pass --trufflehog run as a manual run does.

        So the secrets in the history are verified on the schedule.
        """
        job = jobs_of(workflow)["security-scan"]
        (step,) = [step for step in steps_of(job) if "security-scan.sh" in run_of(step)]
        throwaway_repo.write(
            ".github/scripts/security-scan.sh",
            '#!/usr/bin/env bash\necho "scan: $*"\n',
            executable=True,
        )
        write_step(throwaway_repo, workflow, step)

        result = throwaway_repo.run("run-step.sh", env=step_env(step, context))

        assert truthy(evaluate(text_of(job, "if"), context))
        assert result.returncode == 0, result.output
        assert result.stdout == "scan: --trufflehog run\n"

    def test_the_jobs_own_token_reads_the_dependabot_alerts(self, workflow: Workflow) -> None:
        """The GITHUB_TOKEN reads the alerts only with vulnerability-alerts: read.

        No other job has it.
        """
        job = jobs_of(workflow)["security-scan"]
        (step,) = [step for step in steps_of(job) if "security-scan.sh" in run_of(step)]
        readers = [
            (file_name, job_id)
            for file_name, job_id, other in all_jobs()
            if "vulnerability-alerts" in map_of(other, "permissions")
        ]

        assert map_of(step, "env")["DEPENDABOT_ALERTS_TOKEN"] == "${{ github.token }}"
        assert job["permissions"] == {"contents": "read", "vulnerability-alerts": "read"}
        assert readers == [("security.yml", "security-scan")]


# The last step of a job's Slack messages, which posts when the action did not start.
NOT_POSTED_STEP = "Post that the message was not posted"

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
    path for path in WORKFLOW_FILES if "pull_request" in triggers_of(load(path))
]

# The branches a push runs a workflow on: the default branch and the release branches.
PUSH_BRANCHES = {"master", "release/**"}

# A GitHub-hosted Ubuntu runner by its version, which changes only when the workflow says so.
VERSIONED_UBUNTU = re.compile(r"ubuntu-\d+\.\d+")


class TestEveryWorkflow:
    """Facts true of every workflow and of every job in one."""

    def test_only_the_checks_and_the_slack_messages_run_in_a_cancelled_run(self) -> None:
        """always() is true even in a run someone cancelled.

        The CI job and the check of the release's dry run need it: a skipped required check counts
        as passed. The notify jobs report a cancelled run too. Every step that posts to Slack, the
        step that posts when the action did not start, and the steps that fail the security jobs
        after their message run whatever the steps before them did. Everything else that must run
        after a failure uses !cancelled().
        """
        found = [
            (workflow, job_id, text_of(step, "name") or None)
            for workflow, job_id, job in all_jobs()
            for step in [{"if": job.get("if")}, *steps_of(job)]
            if "always()" in str(step.get("if"))
        ]

        assert found == [
            ("on_release.yml", "notify", None),
            ("on_release.yml", "notify", "Post to Slack"),
            ("on_release.yml", "notify", NOT_POSTED_STEP),
            ("on_release.yml", "release-dry-run", None),
            ("rebuild_images.yml", "notify", None),
            ("rebuild_images.yml", "notify", "Post to Slack"),
            ("rebuild_images.yml", "notify", NOT_POSTED_STEP),
            ("security.yml", "security-scan", "Post where the secrets are to Slack"),
            ("security.yml", "security-scan", "Post the result to Slack"),
            ("security.yml", "security-scan", NOT_POSTED_STEP),
            (
                "security.yml",
                "security-scan",
                "Fail when a source did not complete or a secret works",
            ),
            ("security.yml", "digest", "Post the digest to Slack"),
            ("security.yml", "digest", NOT_POSTED_STEP),
            ("security.yml", "digest", "Fail when a part of the digest could not be read"),
            ("tests.yml", "ci", None),
            ("tests.yml", "notify", None),
            ("tests.yml", "notify", "Post to Slack"),
            ("tests.yml", "notify", NOT_POSTED_STEP),
        ]

    def test_the_stacks_logs_print_after_a_failed_check(self) -> None:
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
    def test_runs_every_step_in_the_strict_shell(self, path: Path) -> None:
        workflow = load(path)

        assert workflow.get("defaults") == {"run": {"shell": STRICT_SHELL}}
        for job_id, job in jobs_of(workflow).items():
            job_run = map_of(map_of(job, "defaults"), "run")
            assert "shell" not in job_run, f"{path.name}: {job_id} sets its own shell"
            for step in steps_of(job):
                assert "shell" not in step, f"{path.name}: a step of {job_id} sets a shell"

    @pytest.mark.parametrize(
        ("workflow", "job_id", "job"),
        list(all_jobs()),
        ids=[f"{name}:{job_id}" for name, job_id, _ in all_jobs()],
    )
    def test_every_job_has_a_timeout_and_a_versioned_ubuntu_runner(
        self, workflow: str, job_id: str, job: Job
    ) -> None:
        assert "timeout-minutes" in job, f"{workflow}: {job_id} has no timeout-minutes"
        assert VERSIONED_UBUNTU.fullmatch(text_of(job, "runs-on")), (
            f"{workflow}: {job_id} runs on {job['runs-on']!r}"
        )

    def test_finds_the_pull_request_workflows(self) -> None:
        assert {path.name for path in PULL_REQUEST_WORKFLOWS} == {
            "e2e-github.yml",
            "mutation.yml",
            "on_release.yml",
            "tests.yml",
        }

    @pytest.mark.parametrize(
        "path",
        [path for path in PULL_REQUEST_WORKFLOWS if path.name != "mutation.yml"],
        ids=lambda path: path.name,
    )
    def test_a_push_to_a_pull_request_cancels_only_its_older_runs(self, path: Path) -> None:
        assert load(path)["concurrency"] == PULL_REQUEST_CONCURRENCY

    @pytest.mark.parametrize("path", WORKFLOW_FILES, ids=lambda path: path.name)
    def test_pushes_run_on_the_default_and_release_branches_only(self, path: Path) -> None:
        push = map_of(triggers_of(load(path)), "push")

        assert set(strs_of(push, "branches")) <= PUSH_BRANCHES


class TestDocsBuild:
    """tests.yml: the documentation site builds from its pnpm lockfile, audited first."""

    @pytest.fixture
    def job(self) -> Job:
        return workflow_jobs("tests.yml")["docs-build"]

    def test_runs_in_the_documentation_directory(self, job: Job) -> None:
        assert job["defaults"] == {"run": {"working-directory": "documentation"}}

    def test_audits_the_lockfile_before_an_install_that_runs_no_script(self, job: Job) -> None:
        """The audit reads the lockfile alone; the build needs no package's install script."""
        runs = [run_of(step) for step in steps_of(job)]
        audit = "pnpm audit --audit-level=moderate"
        install = "pnpm install --frozen-lockfile --ignore-scripts"

        assert audit in runs
        assert [run for run in runs if run.startswith("pnpm install")] == [install]
        assert runs.index(audit) < runs.index(install)


def e2e_run(
    event_name: str, changed: str = "", status: str = "success", requirements: str = "success"
) -> Map:
    """The contexts of tests.yml's E2E job at its Redis run.

    The event, the job status so far (failure after a failed gate or a failed Postgres run), the
    outcome of the step that installs the suite's requirements, and on a pull request what the
    Redis paths rule said.
    """
    steps: Map = {"suite_requirements": {"outcome": requirements}}
    if event_name == "pull_request":
        steps["redis_paths"] = {"outputs": {"changed": changed}}
    return {
        "github": {"event_name": event_name},
        "job": {"status": status},
        "steps": steps,
    }


class TestE2eRedis:
    """tests.yml: the E2E job runs the suite on Postgres, and again on Redis.

    The second run puts the servers' broadcast channel on Redis when a pull request changes the
    Redis code (.github/scripts/redis-paths-changed.sh), on every push and on a manual run: the
    release runs no E2E of its own. The Redis run uses the images the job built and gated once,
    and runs whatever the Postgres run did, so each reports.
    """

    @pytest.fixture
    def workflow(self) -> Workflow:
        return load(WORKFLOWS / "tests.yml")

    @pytest.fixture
    def steps(self, workflow: Workflow) -> list[Step]:
        return steps_of(jobs_of(workflow)["e2e-tests"])

    def suite(self, steps: list[Step], command: str) -> Step:
        (step,) = [step for step in steps if run_of(step).strip() == command]
        return step

    def test_runs_the_suite_on_postgres_and_on_redis_only(self, steps: list[Step]) -> None:
        runs = [run_of(step).strip() for step in steps if run_of(step).startswith(E2E_SUITE)]

        assert runs == [E2E_POSTGRES_RUN, E2E_REDIS_RUN]

    def test_the_redis_run_uses_the_images_the_job_built_and_gated(self, steps: list[Step]) -> None:
        redis = self.suite(steps, E2E_REDIS_RUN)
        builds = [
            index
            for index, step in enumerate(steps)
            if uses_of(step).startswith("docker/build-push-action@")
        ]
        (gate,) = [index for index, step in enumerate(steps) if "image_gate.py" in run_of(step)]
        targets = [text_of(map_of(steps[index], "with"), "target") for index in builds]

        assert redis["working-directory"] == "app-tests"
        assert redis["env"] == {"OPAL_IMAGE_TAG": "test"}
        assert targets == ["client", "server", "client-standalone", "client-cedar"]
        assert max(builds) < gate < steps.index(redis)

    def test_the_paths_rule_runs_on_pull_requests_before_the_builds(
        self, steps: list[Step]
    ) -> None:
        (paths,) = [step for step in steps if step.get("id") == "redis_paths"]
        first_build = next(
            step for step in steps if uses_of(step).startswith("docker/build-push-action@")
        )

        assert paths["if"] == "github.event_name == 'pull_request'"
        assert paths["env"] == {
            "BASE": "${{ github.event.pull_request.base.sha }}",
            "HEAD": "${{ github.event.pull_request.head.sha }}",
        }
        assert run_of(paths).strip() == (
            '.github/scripts/redis-paths-changed.sh "$BASE" "$HEAD" >>"$GITHUB_OUTPUT"'
        )
        assert steps.index(paths) < steps.index(first_build)

    def test_the_redis_run_waits_for_the_suites_requirements(self, steps: list[Step]) -> None:
        (install,) = [step for step in steps if step.get("id") == "suite_requirements"]

        assert run_of(install).strip() == "uv sync --locked --group app-tests"
        assert steps.index(install) < steps.index(self.suite(steps, E2E_REDIS_RUN))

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
            pytest.param(e2e_run("push", status="cancelled"), False, id="in a cancelled run"),
        ],
    )
    def test_runs_on_a_redis_change_and_on_every_push_and_manual_run(
        self, steps: list[Step], context: Map, *, runs: bool
    ) -> None:
        condition = text_of(self.suite(steps, E2E_REDIS_RUN), "if")

        assert truthy(evaluate(condition, context)) is runs

    def test_a_skipped_redis_run_leaves_the_ci_check_to_the_e2e_job(
        self, workflow: Workflow
    ) -> None:
        """The Redis run is a step of the E2E job, not a job of its own.

        When it is skipped the job's result is its other steps', and ci-aggregate.sh never sees a
        skip. A failure still fails the job.
        """
        jobs = jobs_of(workflow)
        redis = self.suite(steps_of(jobs["e2e-tests"]), E2E_REDIS_RUN)

        assert "e2e-tests" in needs_of(jobs["ci"])
        assert "if" not in jobs["e2e-tests"]
        assert "continue-on-error" not in jobs["e2e-tests"]
        assert "continue-on-error" not in redis

    def test_the_suite_takes_the_broadcaster_the_redis_run_names(self) -> None:
        """app-tests/conftest.py adds --broadcaster: postgres by default, and redis for this run."""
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

    def test_the_unit_jobs_redis_is_the_redis_runs(self, workflow: Workflow) -> None:
        """The unit job's Redis service runs the image of the Redis run.

        Dependabot moves the image of the Redis run (docker-compose-redis.yml) but not the unit
        job's Redis service, so its pull request fails here until the service moves with it.
        """
        services = map_of(jobs_of(workflow)["build"], "services")
        override = map_of(load(ROOT / "app-tests" / "docker-compose-redis.yml"), "services")

        assert map_of(services, "redis")["image"] == map_of(override, "broadcast_channel")["image"]

    def test_the_unit_jobs_redis_is_on_the_port_the_unit_tests_use(
        self, workflow: Workflow
    ) -> None:
        """The unit tests that need Redis skip when none answers on their REDIS_PORT.

        So with its Redis on another port the unit job would pass without them. The port is read
        from the files as git has them staged: a working tree may use a Redis of its own.
        """
        found = subprocess.run(
            [executable("git"), "-C", str(ROOT), "grep", "--cached", "-hE", "^REDIS_PORT = "],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        used = {line.removeprefix("REDIS_PORT = ") for line in found.stdout.splitlines()}
        redis = map_of(map_of(jobs_of(workflow)["build"], "services"), "redis")

        assert [f"{port}:6379" for port in used] == strs_of(redis, "ports")

    def test_the_unit_job_fails_without_its_redis_or_a_new_git(self, workflow: Workflow) -> None:
        """The unit tests that need Redis, or git 2.42, would skip without it, and the job pass."""
        (step,) = [
            step
            for step in steps_of(jobs_of(workflow)["build"])
            if step.get("name") == "Test with pytest"
        ]

        assert map_of(step, "env") == {
            "TESTS_REQUIRE_REDIS": "1",
            "TESTS_REQUIRE_GEOMETRIC_REPACK": "1",
        }

    def test_the_redis_override_puts_the_broadcast_channel_on_redis(self) -> None:
        """app-tests/docker-compose-redis.yml puts the E2E stack's broadcast channel on Redis.

        The broadcast channel runs Redis and is healthy when Redis answers, and the servers'
        broadcast URI, which the stack sets to Postgres, points at it.
        """
        stack = map_of(load(ROOT / "app-tests" / "docker-compose.yml"), "services")
        override = map_of(load(ROOT / "app-tests" / "docker-compose-redis.yml"), "services")
        channel = map_of(override, "broadcast_channel")

        assert set(override) == {"broadcast_channel", "opal_server"}
        assert text_of(channel, "image").startswith("redis:")
        assert map_of(channel, "healthcheck")["test"] == ["CMD", "redis-cli", "-e", "ping"]
        assert map_of(override, "opal_server")["environment"] == [
            "OPAL_BROADCAST_URI=redis://broadcast_channel:6379"
        ]
        assert [
            variable
            for variable in strs_of(map_of(stack, "opal_server"), "environment")
            if variable.startswith("OPAL_BROADCAST_URI=")
        ] == ["OPAL_BROADCAST_URI=postgres://postgres:postgres@broadcast_channel:5432/postgres"]


def test_ci_runs_the_newest_uv_whose_checksum_setup_uv_holds() -> None:
    """Each setup-uv release holds the checksums of the uv releases before it, and takes no other.

    So the uv that CI runs moves with setup-uv, in one pull request that can pass. A uv pinned
    beside it would move in a pull request of its own, which fails until setup-uv knows that uv.
    """
    setups = {
        (file_name, job_id): map_of(step, "with")
        for file_name, job_id, job in all_jobs()
        for step in steps_of(job)
        if uses_of(step).startswith("astral-sh/setup-uv@")
    }

    assert setups
    for job, inputs in setups.items():
        assert inputs["version"] == "latest-known", job
        assert inputs["require-checksums"] is True, job
        assert "checksum" not in inputs, job
    assert "uv" not in lock_versions()


def test_the_history_scan_report_redacts_the_secrets_it_finds() -> None:
    """The SARIF report is uploaded to code scanning, so a secret's text must not be in it."""
    runs = [
        run_of(step)
        for step in steps_of(workflow_jobs("security.yml")["gitleaks-history"])
        if "gitleaks git" in run_of(step)
    ]

    assert len(runs) == 1
    assert "--redact" in shlex.split(runs[0].replace("\\\n", " "))


def test_the_release_installs_the_pip_the_image_group_pins() -> None:
    """The release's test venv runs the pip that the image group pins, from uv.lock with its hashes.

    The export prunes every other package of the group, so the venv holds pip alone before the
    wheels: a package the group gains later fails this test until it is pruned too.
    """
    text = (WORKFLOWS / "on_release.yml").read_text(encoding="utf-8")
    (export,) = [
        command
        for command in code_of(text).replace("\\\n", " ").splitlines()
        if "uv export" in command and "--only-group image" in command
    ]
    words = export.split()
    pruned = {words[index + 1] for index, word in enumerate(words) if word == "--prune"}

    assert not re.findall(r"\bpip==", text)
    assert set(group_pins("image")) == {"pip", *pruned}


# The jobs that post to Slack, as (workflow, job id), and the secret that holds each one's webhook.
SLACK_JOBS = {
    ("on_release.yml", "notify"): "PERMITIO_RND_SLACK_WEBHOOK_URL",
    ("rebuild_images.yml", "notify"): "PERMITIO_RND_SLACK_WEBHOOK_URL",
    ("security.yml", "security-scan"): "PERMITIO_SECURITY_ALERTS_SLACK_WEBHOOK_URL",
    ("security.yml", "digest"): "PERMITIO_SECURITY_ALERTS_SLACK_WEBHOOK_URL",
    ("tests.yml", "notify"): "PERMITIO_RND_SLACK_WEBHOOK_URL",
}
RESULTS = "RUNNER_TEMP/results"
DIGEST = "RUNNER_TEMP/digest"


def slack_config(step: Step) -> Map:
    """The config of a step that posts to Slack, with the runner's temporary directory filled in."""
    config = text_of(map_of(step, "with"), "config")
    config = config.replace("${{ runner.temp }}", "RUNNER_TEMP")
    return as_map(parsed(json.loads(config), Path("config")), "config")


def config_files(node: Data) -> list[str]:
    """Every file that a part of a message's config reads."""
    if isinstance(node, list):
        return [name for item in node for name in config_files(item)]
    if isinstance(node, dict):
        own = [as_str(node[key], key) for key in ("file", "new-file") if key in node]
        return own + [name for value in node.values() for name in config_files(value)]
    return []


def not_posted_step(file_name: str, job_id: str) -> Step:
    """The step of a job that posts when the Slack action did not start."""
    steps = steps_of(workflow_jobs(file_name)[job_id])
    (step,) = [step for step in steps if step.get("name") == NOT_POSTED_STEP]
    return step


def test_finds_every_job_that_posts_to_slack() -> None:
    found = [(file_name, job_id) for file_name, job_id, job in all_jobs() if slack_posts(job)]

    assert found == list(SLACK_JOBS)


@pytest.mark.parametrize(("file_name", "job_id"), SLACK_JOBS)
def test_only_the_steps_that_post_get_the_webhook(file_name: str, job_id: str) -> None:
    secret = SLACK_JOBS[file_name, job_id]
    job = workflow_jobs(file_name)[job_id]
    posts = slack_posts(job)
    readers = [step for step in steps_of(job) if secret in context_reads(step, "secrets")]
    job_itself = {key: value for key, value in job.items() if key != "steps"}

    assert readers == [*posts, not_posted_step(file_name, job_id)]
    assert context_reads(job_itself, "secrets") == []
    for post in posts:
        assert map_of(post, "with")["webhook-url"] == f"${{{{ secrets.{secret} }}}}"
        assert context_reads(post, "secrets") == [secret]


def test_no_other_job_reads_a_slack_webhook() -> None:
    readers = {
        ((file_name, job_id), name)
        for file_name, job_id, job in all_jobs()
        for name in context_reads(job, "secrets")
        if "SLACK" in name.upper()
    }

    assert readers == set(SLACK_JOBS.items())


@pytest.mark.parametrize(("file_name", "job_id"), SLACK_JOBS)
def test_a_slack_messages_config_holds_no_value_from_outside(file_name: str, job_id: str) -> None:
    """An expression in config becomes a part of its JSON, so only the runner's own path is one."""
    for post in slack_posts(workflow_jobs(file_name)[job_id]):
        config = text_of(map_of(post, "with"), "config")

        assert slack_config(post)
        assert {found.strip() for found in expressions_in(config)} <= {"runner.temp"}


def test_the_release_message_lists_the_jobs_its_notify_job_needs() -> None:
    """The message reads one result per job, so its list must name each job the notify job needs.

    A job that is added to the notify job's needs and not to the list makes the message fail, and a
    job on the list that the notify job does not need is never waited for.
    """
    notify = workflow_jobs("on_release.yml")["notify"]
    (post,) = slack_posts(notify)
    config = slack_config(post)
    listed = [
        job if isinstance(job, str) else text_of(as_map(job, "a job"), "job")
        for job in list_of(config, "jobs")
    ]

    assert sorted(listed) == sorted(needs_of(notify))
    assert strs_of(config, "publish-job") == ["publish-images", "publish-packages"]


def test_the_scans_messages_read_every_file_the_scan_writes() -> None:
    """A source that is added to security-scan.sh and to no message would fail without a word."""
    script = (ROOT / ".github" / "scripts" / "security-scan.sh").read_text(encoding="utf-8")
    sources = {
        name
        for names in re.findall(r"^\s*names\+?=\((.*?)\)", script, re.DOTALL | re.MULTILINE)
        for name in names.split()
    }
    job = workflow_jobs("security.yml")["security-scan"]
    (scan,) = [step for step in steps_of(job) if "security-scan.sh" in run_of(step)]
    read = [name for post in slack_posts(job) for name in config_files(slack_config(post))]
    texts = {"history-secrets": "new.txt", "verified-secrets": "verified.txt"}

    assert map_of(scan, "env")["RESULTS_DIR"] == "${{ runner.temp }}/results"
    assert len(sources) == len(read) == len(set(read))
    assert set(read) == {f"{RESULTS}/{texts.get(name, f'{name}.json')}" for name in sources}


def test_the_digests_message_reads_every_file_the_facts_script_writes() -> None:
    script = (ROOT / ".github" / "scripts" / "digest-facts.sh").read_text(encoding="utf-8")
    sources = re.findall(r"^save (\S+) ", script, re.MULTILINE)
    job = workflow_jobs("security.yml")["digest"]
    (facts,) = [step for step in steps_of(job) if "digest-facts.sh" in run_of(step)]
    (post,) = slack_posts(job)

    assert run_of(facts) == '.github/scripts/digest-facts.sh "$RUNNER_TEMP/digest"'
    assert config_files(slack_config(post)) == [f"{DIGEST}/{name}.json" for name in sources]


@pytest.mark.parametrize(
    ("outputs", "code"),
    [
        pytest.param({"code": "0"}, 0, id="every source completed"),
        pytest.param({"code": "1"}, 1, id="a verified secret"),
        pytest.param({"code": "2"}, 2, id="a source did not complete"),
        pytest.param({}, 2, id="the scan did not end"),
    ],
)
def test_the_scan_job_ends_as_the_scan_did(
    throwaway_repo: ThrowawayRepo, outputs: dict[str, str], code: int
) -> None:
    """The scan ends with 0, so that its message is posted; the job's last step fails the job."""
    workflow = load(WORKFLOWS / "security.yml")
    step = steps_of(jobs_of(workflow)["security-scan"])[-1]
    write_step(throwaway_repo, workflow, step)

    result = throwaway_repo.run("run-step.sh", env={"CODE": outputs.get("code", "")})

    assert step["if"] == "${{ always() }}"
    assert map_of(step, "env") == {"CODE": "${{ steps.scan.outputs.code }}"}
    assert result.returncode == code, result.output


@pytest.mark.parametrize(
    ("complete", "fails"),
    [
        pytest.param("true", False, id="every part was read"),
        pytest.param("false", True, id="a part could not be read"),
        pytest.param("", True, id="the action did not start"),
    ],
)
def test_the_digest_job_fails_when_a_part_could_not_be_read(complete: str, *, fails: bool) -> None:
    step = steps_of(workflow_jobs("security.yml")["digest"])[-1]
    context: Map = {
        "job": {"status": "success"},
        "steps": {"post": {"outputs": {"complete": complete}}},
    }

    assert run_of(step) == "exit 2"
    assert truthy(evaluate(text_of(step, "if"), context)) is fails


# A curl stand-in for the step that posts when the action did not start: it keeps its arguments,
# what its --config file says and the payload it is given on stdin.
SLACK_CURL = r"""printf '%s\n' "$@" >>"$CURL_ARGS"
previous=''
for arg in "$@"; do
  if [[ $previous == --config ]]; then
    cat -- "$arg" >>"$CURL_CONFIG"
  fi
  previous=$arg
done
cat >>"$CURL_PAYLOAD"
"""
HTTPS_WEBHOOK = "https://hooks.slack.com/services/T000/B000/planted"
RUN_URL = "https://github.com/permitio/opal/actions/runs/4242"
RUNNER_VALUES: Map = {
    "github": {
        "repository": "permitio/opal",
        "server_url": "https://github.com",
        "run_id": "4242",
    }
}


def not_posted_env(step: Step, webhook: str) -> dict[str, str]:
    """The variables that the step gets from its workflow, with the webhook it is given."""
    return {**step_env(step, RUNNER_VALUES), "WEBHOOK": webhook}


@pytest.mark.parametrize(("file_name", "job_id"), SLACK_JOBS)
def test_a_job_posts_from_curl_when_the_slack_action_did_not_start(
    throwaway_repo: ThrowawayRepo, file_name: str, job_id: str
) -> None:
    """The step posts one fixed text with the run's link.

    The URL reaches curl through a --config file, so it is not in the process list.
    """
    step = not_posted_step(file_name, job_id)
    write_step(throwaway_repo, load(WORKFLOWS / file_name), step)
    tmp = throwaway_repo.tmp
    throwaway_repo.stub("curl", SLACK_CURL)

    result = throwaway_repo.run(
        "run-step.sh",
        env={
            **not_posted_env(step, HTTPS_WEBHOOK),
            "CURL_ARGS": str(tmp / "curl-args"),
            "CURL_CONFIG": str(tmp / "curl-config"),
            "CURL_PAYLOAD": str(tmp / "curl-payload"),
        },
    )

    assert result.returncode == 0, result.output
    assert result.output == ""
    arguments = (tmp / "curl-args").read_text()
    assert HTTPS_WEBHOOK not in arguments
    assert "--proto\n=https\n" in arguments
    assert (tmp / "curl-config").read_text() == f'url = "{HTTPS_WEBHOOK}"\n'
    payload = json.loads((tmp / "curl-payload").read_text())
    assert list(payload) == ["text"]
    assert payload["text"].startswith(":x: ")
    assert " permitio/opal " in payload["text"]
    assert payload["text"].endswith(f". <{RUN_URL}|View the run>")


@pytest.mark.parametrize(("file_name", "job_id"), SLACK_JOBS)
def test_curl_refuses_a_webhook_that_is_not_https(
    throwaway_repo: ThrowawayRepo, file_name: str, job_id: str
) -> None:
    """The real curl, which refuses the URL's scheme before it connects."""
    step = not_posted_step(file_name, job_id)
    write_step(throwaway_repo, load(WORKFLOWS / file_name), step)

    result = throwaway_repo.run(
        "run-step.sh", env=not_posted_env(step, "http://127.0.0.1:1/services/planted")
    )

    unsupported_protocol = 1
    assert result.returncode == unsupported_protocol, result.output
    assert "planted" not in result.output


@pytest.mark.parametrize(
    ("outcome", "runs"),
    [
        pytest.param("", True, id="the action did not start"),
        pytest.param("posted", False, id="posted"),
        pytest.param("nothing", False, id="nothing to post"),
        pytest.param("not-configured", False, id="no webhook"),
        pytest.param("failed", False, id="the action reported its own failure"),
    ],
)
@pytest.mark.parametrize(("file_name", "job_id"), SLACK_JOBS)
def test_the_curl_step_runs_only_when_the_slack_action_did_not_start(
    file_name: str, job_id: str, outcome: str, *, runs: bool
) -> None:
    step = not_posted_step(file_name, job_id)
    context: Map = {
        "job": {"status": "failure"},
        "steps": {"post": {"outputs": {"outcome": outcome}}},
    }

    assert [post.get("id") for post in slack_posts(workflow_jobs(file_name)[job_id])][-1] == "post"
    assert truthy(evaluate(text_of(step, "if"), context)) is runs


def test_every_copy_of_the_curl_step_is_the_same_but_for_its_text() -> None:
    """Slack reads the text as it is, so it holds only values that the runner sets."""
    steps = {job: not_posted_step(*job) for job in SLACK_JOBS}

    assert len({run_of(step) for step in steps.values()}) == 1
    for job, step in steps.items():
        env = map_of(step, "env")
        assert set(env) == {"WEBHOOK", "TEXT", "RUN"}
        assert env["WEBHOOK"] == f"${{{{ secrets.{SLACK_JOBS[job]} }}}}"
        assert [found.strip() for found in expressions_in(env["TEXT"])] == ["github.repository"]
        assert [found.strip() for found in expressions_in(env["RUN"])] == [
            "github.server_url",
            "github.repository",
            "github.run_id",
        ]
