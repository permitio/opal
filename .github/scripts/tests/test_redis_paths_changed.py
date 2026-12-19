"""Tests of .github/scripts/redis-paths-changed.sh.

It tells the E2E job of tests.yml whether a pull request changes the Redis code, so that the job
runs the E2E suite on a Redis broadcaster as well.

Each test makes a throwaway repository with a master branch and a pull request branch off it, and
runs the script on the two the way the job does.
"""

import os
import subprocess

import pytest

from conftest import ScriptRun, ThrowawayRepo

SCRIPT = ".github/scripts/redis-paths-changed.sh"
SERVER = "packages/opal-server/opal_server"
SERVER_PYPROJECT = "packages/opal-server/pyproject.toml"
COMMON_PYPROJECT = "packages/opal-common/pyproject.toml"
UV_LOCK = "uv.lock"
SUITE_CONFTEST = (
    'CHOICES = ("postgres", "redis")\n'
    'if broadcaster == "redis":\n'
    "    files.append(REDIS_COMPOSE_FILE)\n"
    "TIMEOUT = 60\n"
)


def locked(name: str, version: str) -> str:
    """A package of uv.lock, which names the package in its file's URL, beside the version."""
    file = f"{name.replace('-', '_')}-{version}.tar.gz"
    return (
        f'[[package]]\nname = "{name}"\nversion = "{version}"\n'
        f'sdist = {{ url = "https://files.pythonhosted.org/packages/{file}" }}\n\n'
    )


def lock(**versions: str) -> str:
    """A uv.lock of the packages below, at these versions unless the call names another."""
    pins = {
        "asyncpg": "0.30.0",
        "fastapi_websocket_pubsub": "1.0.1",
        "permit_broadcaster": "0.2.7",
        "redis": "4.6.0",
        "requests": "2.34.2",
    }
    return "".join(
        locked(name.replace("_", "-"), version) for name, version in (pins | versions).items()
    )


def pyproject(*dependencies: str) -> str:
    lines = "".join(f'    "{dependency}",\n' for dependency in dependencies)
    return f"[project]\ndependencies = [\n{lines}]\n"


class Repository:
    """A throwaway repository with the script and the code it reads.

    The script, the Redis code, a server module, the docs, the E2E suite's modules and the
    packages' requirements, committed on master, with the branch pr checked out from it.
    """

    def __init__(self, repo: ThrowawayRepo) -> None:
        self.repo = repo
        repo.copy(SCRIPT)
        for name in (
            "broadcast_redis",
            "pubsub",
            "pubsub_resilience",
            "redis_utils",
            "publisher",
        ):
            repo.write(f"{SERVER}/{name}.py", f"NAME = {name!r}\n")
        repo.write(f"{SERVER}/server.py", "SERVER = 1\n")
        repo.write("documentation/docs/index.mdx", "# OPAL\n")
        repo.write(
            SERVER_PYPROJECT,
            pyproject("click>=8.1.3,<9", "redis>=4.6.0,<5", "permit-broadcaster[postgres]==0.2.7"),
        )
        repo.write(COMMON_PYPROJECT, pyproject("fastapi_websocket_pubsub[postgres]>=1.0.1,<2"))
        repo.write(UV_LOCK, lock())
        repo.write("app-tests/docker-compose.yml", "services: {}\n")
        repo.write("app-tests/conftest.py", SUITE_CONFTEST)
        repo.write("app-tests/git-leak/conftest.py", 'REDIS = "redis://redis:6379"\n')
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

    def change(self, path: str, text: str) -> None:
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


def test_a_change_to_the_redis_broadcaster_says_yes(repository: Repository) -> None:
    repository.change(f"{SERVER}/broadcast_redis.py", "NAME = 'changed'\n")

    result = repository.run_on_the_pull_request()

    assert result.returncode == 0, result.output
    assert result.stdout == "changed=true\n"
    assert f"{SERVER}/broadcast_redis.py" in result.stderr


def test_a_docs_only_change_says_no(repository: Repository) -> None:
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
        f"{SERVER}/publisher.py",
        "app-tests/docker-compose.yml",
        "app-tests/docker-compose-redis.yml",
    ],
)
def test_each_file_of_the_redis_code_says_yes(repository: Repository, path: str) -> None:
    repository.change(path, "changed: true\n")

    result = repository.run_on_the_pull_request()

    assert result.stdout == "changed=true\n", result.output


def test_another_server_module_says_no(repository: Repository) -> None:
    repository.change(f"{SERVER}/server.py", "SERVER = 2\n")

    result = repository.run_on_the_pull_request()

    assert result.stdout == "changed=false\n", result.output


def test_moving_the_redis_broadcaster_away_says_yes(repository: Repository) -> None:
    repository.git("mv", f"{SERVER}/broadcast_redis.py", f"{SERVER}/broadcast_old.py")
    repository.commit("move")

    result = repository.run_on_the_pull_request()

    assert result.stdout == "changed=true\n", result.output


@pytest.mark.parametrize(
    ("path", "text"),
    [
        pytest.param(
            SERVER_PYPROJECT,
            pyproject("click>=8.1.3,<9", "redis>=4.6.1,<5", "permit-broadcaster[postgres]==0.2.7"),
            id="the server's redis range",
        ),
        pytest.param(UV_LOCK, lock(redis="4.6.1"), id="the locked redis"),
        pytest.param(
            "pyproject.toml",
            pyproject("redis==4.6.1"),
            id="a redis line of the root pyproject.toml",
        ),
        pytest.param(
            SERVER_PYPROJECT,
            pyproject("click>=8.1.3,<9", "redis>=4.6.0,<5", "permit-broadcaster[postgres]==0.2.8"),
            id="the server's permit-broadcaster pin",
        ),
        pytest.param(UV_LOCK, lock(permit_broadcaster="0.2.8"), id="the locked permit-broadcaster"),
        pytest.param(
            COMMON_PYPROJECT,
            pyproject("fastapi_websocket_pubsub[postgres]>=1.0.2,<2"),
            id="the packages' fastapi_websocket_pubsub range",
        ),
        pytest.param(
            UV_LOCK,
            lock(fastapi_websocket_pubsub="1.0.2"),
            id="the locked fastapi-websocket-pubsub",
        ),
    ],
)
def test_a_redis_line_of_the_requirements_says_yes(
    repository: Repository, path: str, text: str
) -> None:
    repository.change(path, text)

    result = repository.run_on_the_pull_request()

    assert result.stdout == "changed=true\n", result.output
    assert path in result.stderr


@pytest.mark.parametrize(
    ("path", "text"),
    [
        pytest.param(
            SERVER_PYPROJECT,
            pyproject("click>=8.1.4,<9", "redis>=4.6.0,<5", "permit-broadcaster[postgres]==0.2.7"),
            id="the server's click range",
        ),
        pytest.param(UV_LOCK, lock(requests="2.35.0"), id="the locked requests"),
        pytest.param(
            UV_LOCK, lock(asyncpg="0.31.0"), id="a library that permit-broadcaster requires"
        ),
    ],
)
def test_another_line_of_the_requirements_says_no(
    repository: Repository, path: str, text: str
) -> None:
    repository.change(path, text)

    result = repository.run_on_the_pull_request()

    assert result.stdout == "changed=false\n", result.output


def test_a_redis_line_of_the_e2e_suite_says_yes(repository: Repository) -> None:
    """The Redis lane's own lines in the suite.

    Such as its readiness check in stack.py and the compose file conftest.py adds for
    --broadcaster=redis.
    """
    repository.change(
        "app-tests/stack.py", 'BROADCASTER_READY = {"redis": ("redis-cli", "ping")}\n'
    )

    result = repository.run_on_the_pull_request()

    assert result.stdout == "changed=true\n", result.output
    assert "app-tests/stack.py" in result.stderr


def test_another_line_of_the_e2e_suite_says_no(repository: Repository) -> None:
    repository.change(
        "app-tests/conftest.py", SUITE_CONFTEST.replace("TIMEOUT = 60", "TIMEOUT = 90")
    )

    result = repository.run_on_the_pull_request()

    assert result.stdout == "changed=false\n", result.output


def test_a_redis_line_of_the_scope_bed_says_no(repository: Repository) -> None:
    """app-tests/git-leak runs in a job of its own.

    The Redis lane of the E2E suite does not cover it.
    """
    repository.change("app-tests/git-leak/conftest.py", 'REDIS = "redis://other:6379"\n')

    result = repository.run_on_the_pull_request()

    assert result.stdout == "changed=false\n", result.output


def test_counts_only_what_the_pull_request_changes(repository: Repository) -> None:
    """A Redis change that reached master after the branch point is not the pull request's.

    The diff starts at the merge base, as GitHub's does.
    """
    repository.change("documentation/docs/index.mdx", "# OPAL, changed\n")
    repository.git("checkout", "-q", "master")
    repository.change(f"{SERVER}/broadcast_redis.py", "NAME = 'on master'\n")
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
    assert "usage: redis-paths-changed.sh <base> <head>" in result.stderr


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
