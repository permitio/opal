"""Tests of .github/scripts/release-paths-changed.sh.

It tells the version job of on_release.yml whether a pull request changes what the release builds
or runs, so that the release's dry run builds only then.

Each test makes a throwaway repository with a master branch and a pull request branch off it, and
runs the script on the two the way the job does.
"""

import os
import subprocess

import pytest

from conftest import ScriptRun, ThrowawayRepo

SCRIPT = ".github/scripts/release-paths-changed.sh"
DOCKERFILE = "docker/Dockerfile"
SERVER_MODULE = "packages/opal-server/opal_server/server.py"


class Repository:
    """A throwaway repository with the script, a file of the release, a server module and a doc.

    They are committed on master, and the branch pr is checked out from it.
    """

    def __init__(self, repo: ThrowawayRepo) -> None:
        self.repo = repo
        repo.copy(SCRIPT)
        repo.write(DOCKERFILE, "FROM scratch\n")
        repo.write(SERVER_MODULE, "SERVER = 1\n")
        repo.write("documentation/docs/index.mdx", "# OPAL\n")
        self.git("init", "-q", "-b", "master")
        self.commit("base")
        self.git("checkout", "-q", "-b", "pr")

    def git(self, *args: str) -> str:
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.repo.home),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
        }
        return subprocess.run(
            ["git", *args],  # noqa: S607 -- git is the test's own command, found on PATH
            cwd=self.repo.root,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout

    def commit(self, message: str) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def change(self, path: str, text: str = "changed\n") -> None:
        """Write a file on the checked-out branch and commit it."""
        self.repo.write(path, text)
        self.commit(f"change {path}")

    def run(self, *args: str) -> ScriptRun:
        return self.repo.run(SCRIPT, *args)

    def run_on_the_pull_request(self) -> ScriptRun:
        return self.run("master", "pr")


@pytest.fixture
def repository(throwaway_repo: ThrowawayRepo) -> Repository:
    return Repository(throwaway_repo)


@pytest.mark.parametrize(
    "path",
    [
        DOCKERFILE,
        "docker/docker_files/policy_test/authz.rego",
        "scripts/start.sh",
        "packages/opal-server/pyproject.toml",
        "packages/opal-common/hatch_readme.py",
        "pyproject.toml",
        "uv.lock",
        ".python-version",
        "semver2pypi.py",
        ".github/workflows/on_release.yml",
        ".github/scripts/image_gate.py",
        ".github/image-waivers.toml",
        ".github/binaries.lock",
        ".dockerignore",
    ],
)
def test_a_file_that_the_release_reads_says_yes(repository: Repository, path: str) -> None:
    repository.change(path)

    result = repository.run_on_the_pull_request()

    assert result.returncode == 0, result.output
    assert result.stdout == "changed=true\n"
    assert result.stderr == f"release-paths-changed: {path} changed\n"


@pytest.mark.parametrize(
    "path",
    [
        pytest.param("documentation/docs/index.mdx", id="a page of the docs"),
        pytest.param(SERVER_MODULE, id="a module of a package"),
        pytest.param(".github/workflows/tests.yml", id="another workflow"),
        pytest.param(".github/scripts/tests/test_image_gate.py", id="a test of a script"),
        pytest.param("documentation/pyproject.toml", id="the name of a path, elsewhere"),
        pytest.param(
            "packages/opal-server/opal_server/pyproject.toml",
            id="a path whose * would cross a directory",
        ),
    ],
)
def test_a_file_that_the_release_does_not_read_says_no(repository: Repository, path: str) -> None:
    repository.change(path)

    result = repository.run_on_the_pull_request()

    assert result.returncode == 0, result.output
    assert result.stdout == "changed=false\n"


def test_names_each_file_of_the_release_and_no_other(repository: Repository) -> None:
    repository.change("documentation/docs/index.mdx")
    repository.change("uv.lock")
    repository.change(DOCKERFILE)

    result = repository.run_on_the_pull_request()

    assert result.stdout == "changed=true\n", result.output
    assert result.stderr.splitlines() == [
        f"release-paths-changed: {DOCKERFILE} changed",
        "release-paths-changed: uv.lock changed",
    ]


def test_a_pull_request_without_a_change_says_no(repository: Repository) -> None:
    result = repository.run_on_the_pull_request()

    assert result.returncode == 0, result.output
    assert result.stdout == "changed=false\n"


def test_removing_a_file_of_the_release_says_yes(repository: Repository) -> None:
    repository.git("rm", "-q", DOCKERFILE)
    repository.commit("remove")

    result = repository.run_on_the_pull_request()

    assert result.stdout == "changed=true\n", result.output


def test_moving_a_file_of_the_release_away_says_yes(repository: Repository) -> None:
    repository.git("mv", DOCKERFILE, "Dockerfile.old")
    repository.commit("move")

    result = repository.run_on_the_pull_request()

    assert result.stdout == "changed=true\n", result.output


def test_counts_only_what_the_pull_request_changes(repository: Repository) -> None:
    """A change of the release that reached master after the branch point is not counted.

    The diff starts at the merge base, as GitHub's does.
    """
    repository.change("documentation/docs/index.mdx")
    repository.git("checkout", "-q", "master")
    repository.change(DOCKERFILE)
    repository.git("checkout", "-q", "pr")

    result = repository.run_on_the_pull_request()

    assert result.stdout == "changed=false\n", result.output


@pytest.mark.parametrize(
    "args", [(), ("master",), ("master", "pr", "extra")], ids=["none", "one", "three"]
)
def test_wrong_arguments_fail_with_the_usage(repository: Repository, args: tuple[str, ...]) -> None:
    result = repository.run(*args)

    assert result.returncode == 2, result.output
    assert result.stdout == ""
    assert "usage: release-paths-changed.sh <base> <head>" in result.stderr


def test_a_commit_git_does_not_have_fails_and_names_it(repository: Repository) -> None:
    missing = "0" * 40

    result = repository.run(missing, "pr")

    assert result.returncode == 2, result.output
    assert result.stdout == ""
    assert missing in result.stderr
    assert "fetch-depth: 0" in result.stderr


def test_a_revision_that_looks_like_an_option_fails(repository: Repository) -> None:
    """Git would read it as an option, so the script refuses it first."""
    result = repository.run("--output=x", "pr")

    assert result.returncode == 2, result.output
    assert result.stdout == ""
    assert '"--output=x" is an option, not a commit' in result.stderr


def test_commits_with_no_merge_base_fail(repository: Repository) -> None:
    repository.git("checkout", "-q", "--orphan", "other")
    repository.commit("unrelated")

    result = repository.run("other", "pr")

    assert result.returncode == 2, result.output
    assert result.stdout == ""
    assert '"other" and "pr" have no merge base' in result.stderr
