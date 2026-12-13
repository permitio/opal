"""Tests of .github/scripts/redis-paths-changed.sh, which tells the E2E job of
tests.yml whether a pull request changes the Redis code, so that the job runs
the E2E suite on a Redis broadcaster as well.

Each test makes a throwaway repository with a master branch and a pull request
branch off it, and runs the script on the two the way the job does.
"""

import os
import subprocess

import pytest

SCRIPT = ".github/scripts/redis-paths-changed.sh"
SERVER = "packages/opal-server/opal_server"
SERVER_REQUIREMENTS = "packages/opal-server/requirements.txt"
IMAGE_LOCK = "docker/lock/requirements.txt"
REDIS_PIN = "redis==4.6.0 \\\n    --hash=sha256:aaaa\n    # via -r requirements.txt\n"
REQUESTS_PIN = "requests==2.34.2 \\\n    --hash=sha256:bbbb\n"


class Repository:
    """A throwaway repository: the script, the Redis code, a server module,
    the docs and the requirements, committed on master, with the branch pr
    checked out from it."""

    def __init__(self, repo) -> None:
        self.repo = repo
        repo.copy(SCRIPT)
        for name in ("broadcast_redis", "pubsub", "pubsub_resilience", "redis_utils"):
            repo.write(f"{SERVER}/{name}.py", f"NAME = {name!r}\n")
        repo.write(f"{SERVER}/server.py", "SERVER = 1\n")
        repo.write("documentation/docs/index.mdx", "# OPAL\n")
        repo.write(SERVER_REQUIREMENTS, "click>=8.1.3,<9\nredis>=4.6.0,<5\n")
        repo.write(IMAGE_LOCK, REDIS_PIN + REQUESTS_PIN)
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
            ["git", *args],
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

    def change(self, path: str, text: str) -> None:
        """Write a file on the checked-out branch and commit it."""
        self.repo.write(path, text)
        self.commit(f"change {path}")

    def run(self, *args: str):
        return self.repo.run(SCRIPT, *args)

    def run_on_the_pull_request(self):
        return self.run("master", "pr")


@pytest.fixture
def repository(throwaway_repo):
    return Repository(throwaway_repo)


def test_a_change_to_the_redis_broadcaster_says_yes(repository):
    repository.change(f"{SERVER}/broadcast_redis.py", "NAME = 'changed'\n")

    result = repository.run_on_the_pull_request()

    assert result.returncode == 0, result.output
    assert result.stdout == "changed=true\n"
    assert f"{SERVER}/broadcast_redis.py" in result.stderr


def test_a_docs_only_change_says_no(repository):
    repository.change("documentation/docs/index.mdx", "# OPAL, changed\n")

    result = repository.run_on_the_pull_request()

    assert result.returncode == 0, result.output
    assert result.stdout == "changed=false\n"


@pytest.mark.parametrize(
    "path",
    [
        f"{SERVER}/broadcast_redis.py",
        f"{SERVER}/pubsub.py",
        f"{SERVER}/pubsub_resilience.py",
        f"{SERVER}/redis_utils.py",
        "app-tests/docker-compose-redis.yml",
    ],
)
def test_each_file_of_the_redis_code_says_yes(repository, path):
    repository.change(path, "changed: true\n")

    result = repository.run_on_the_pull_request()

    assert result.stdout == "changed=true\n", result.output


def test_another_server_module_says_no(repository):
    repository.change(f"{SERVER}/server.py", "SERVER = 2\n")

    result = repository.run_on_the_pull_request()

    assert result.stdout == "changed=false\n", result.output


def test_moving_the_redis_broadcaster_away_says_yes(repository):
    repository.git("mv", f"{SERVER}/broadcast_redis.py", f"{SERVER}/broadcast_old.py")
    repository.commit("move")

    result = repository.run_on_the_pull_request()

    assert result.stdout == "changed=true\n", result.output


@pytest.mark.parametrize(
    ("path", "text"),
    [
        pytest.param(
            SERVER_REQUIREMENTS,
            "click>=8.1.3,<9\nredis>=4.6.1,<5\n",
            id="the server's redis range",
        ),
        pytest.param(
            IMAGE_LOCK,
            REDIS_PIN.replace("4.6.0", "4.6.1") + REQUESTS_PIN,
            id="the images' redis pin",
        ),
        pytest.param(
            "requirements.txt", "redis==4.6.1\n", id="a redis line in another file"
        ),
    ],
)
def test_a_redis_line_of_the_requirements_says_yes(repository, path, text):
    repository.change(path, text)

    result = repository.run_on_the_pull_request()

    assert result.stdout == "changed=true\n", result.output
    assert path in result.stderr


@pytest.mark.parametrize(
    ("path", "text"),
    [
        pytest.param(
            SERVER_REQUIREMENTS,
            "click>=8.1.4,<9\nredis>=4.6.0,<5\n",
            id="the server's click range",
        ),
        pytest.param(
            IMAGE_LOCK,
            REDIS_PIN + REQUESTS_PIN.replace("2.34.2", "2.35.0"),
            id="the images' requests pin",
        ),
    ],
)
def test_another_line_of_the_requirements_says_no(repository, path, text):
    repository.change(path, text)

    result = repository.run_on_the_pull_request()

    assert result.stdout == "changed=false\n", result.output


def test_counts_only_what_the_pull_request_changes(repository):
    """A Redis change that reached master after the branch point is not the
    pull request's: the diff starts at the merge base, as GitHub's does."""
    repository.change("documentation/docs/index.mdx", "# OPAL, changed\n")
    repository.git("checkout", "-q", "master")
    repository.change(f"{SERVER}/broadcast_redis.py", "NAME = 'on master'\n")
    repository.git("checkout", "-q", "pr")

    result = repository.run_on_the_pull_request()

    assert result.stdout == "changed=false\n", result.output


@pytest.mark.parametrize(
    "args", [(), ("master",), ("master", "pr", "extra")], ids=["none", "one", "three"]
)
def test_wrong_arguments_fail_with_the_usage(repository, args):
    result = repository.run(*args)

    assert result.returncode == 2, result.output
    assert result.stdout == ""
    assert "usage: redis-paths-changed.sh <base> <head>" in result.stderr


def test_a_commit_git_does_not_have_fails_and_names_it(repository):
    missing = "0" * 40

    result = repository.run(missing, "pr")

    assert result.returncode == 2, result.output
    assert result.stdout == ""
    assert missing in result.stderr
    assert "fetch-depth: 0" in result.stderr


def test_a_revision_that_looks_like_an_option_fails(repository):
    """git would read it as an option, so the script refuses it first."""
    result = repository.run("--output=x", "pr")

    assert result.returncode == 2, result.output
    assert result.stdout == ""
    assert '"--output=x" is an option, not a commit' in result.stderr


def test_commits_with_no_merge_base_fail(repository):
    repository.git("checkout", "-q", "--orphan", "other")
    repository.commit("unrelated")

    result = repository.run("other", "pr")

    assert result.returncode == 2, result.output
    assert result.stdout == ""
    assert '"other" and "pr" have no merge base' in result.stderr
