# ruff: noqa: INP001  # pytest imports these modules from their directory, not a package.
"""Fixtures of the E2E suite: one compose stack for the whole run.

The stack has its policy repo on the stack's Gitea, or on github.com over SSH
in the GitHub lane, and the servers' broadcast channel on Postgres, or on
Redis in the Redis lane.
"""

import os
from typing import TYPE_CHECKING, cast

import pytest
from stack import (
    CLIENT_CONNECTED,
    CLIENT_GOT_POLICY,
    CLIENT_LOADED_STATIC_DATA,
    COMPOSE_FILE,
    GITHUB_COMPOSE_FILE,
    REDIS_COMPOSE_FILE,
    REPLICAS,
    Compose,
    Fleet,
    Gitea,
    GitHubPolicyRepo,
    OpalAuth,
    PolicyRepo,
    create_auth,
    new_test_branch,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

# The scope bed has its own stack, fixtures and pytest.ini.
collect_ignore = ["git-leak"]

DEPLOY_KEY_VARIABLE = "OPAL_TESTS_POLICY_REPO_DEPLOY_KEY"
_COMPOSE_LOGS = pytest.StashKey[str]()


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--policy-repo",
        choices=("gitea", "github"),
        default="gitea",
        help="where the servers' policy repo is: on the stack's Gitea over HTTP "
        "(default), or on github.com over SSH with the deploy key in "
        f"${DEPLOY_KEY_VARIABLE}",
    )
    parser.addoption(
        "--broadcaster",
        choices=("postgres", "redis"),
        default="postgres",
        help="the servers' broadcast channel: Postgres (default), or Redis with "
        "docker-compose-redis.yml on top of the stack",
    )


def pytest_configure(config: pytest.Config) -> None:
    lane = config.getoption("--policy-repo")
    if lane == "github" and not os.environ.get(DEPLOY_KEY_VARIABLE, ""):
        msg = (
            f"--policy-repo=github pushes to the policy repo on github.com: set "
            f"{DEPLOY_KEY_VARIABLE} to a deploy key with write access"
        )
        raise pytest.UsageError(msg)


def pytest_terminal_summary(
    terminalreporter: pytest.TerminalReporter,
    exitstatus: pytest.ExitCode,  # noqa: ARG001  # pytest's hook signature
    config: pytest.Config,
) -> None:
    logs = config.stash.get(_COMPOSE_LOGS, "")
    if logs:
        terminalreporter.section("docker compose logs")
        terminalreporter.write(logs)


@pytest.fixture(scope="session")
def lane(request: pytest.FixtureRequest) -> str:
    # The option's value is one of its str choices.
    return cast("str", request.config.getoption("--policy-repo"))


@pytest.fixture(scope="session")
def broadcaster(request: pytest.FixtureRequest) -> str:
    # The option's value is one of its str choices.
    return cast("str", request.config.getoption("--broadcaster"))


@pytest.fixture(scope="session")
def auth(tmp_path_factory: pytest.TempPathFactory) -> OpalAuth:
    tag = os.environ.get("OPAL_IMAGE_TAG") or "latest"
    return create_auth(tmp_path_factory.mktemp("auth"), f"permitio/opal-server:{tag}")


@pytest.fixture(scope="session")
def branch() -> str:
    """The policy repo branch the servers track, new for each run."""
    return new_test_branch()


@pytest.fixture(scope="session")
def compose(
    request: pytest.FixtureRequest,
    auth: OpalAuth,
    lane: str,
    broadcaster: str,
    branch: str,
) -> Iterator[Compose]:
    """The stack's compose project, down before the run and after it.

    When a test failed, the run ends with the stack's logs.
    """
    files = [COMPOSE_FILE]
    variables = {
        **auth.server_variables(),
        "OPAL_CLIENT_TOKEN": auth.client_token,
        "POLICY_REPO_BRANCH": branch,
    }
    if lane == "github":
        files.append(GITHUB_COMPOSE_FILE)
        deploy_key = os.environ[DEPLOY_KEY_VARIABLE].strip()
        variables["OPAL_POLICY_REPO_SSH_KEY"] = deploy_key.replace("\n", "_")
    if broadcaster == "redis":
        files.append(REDIS_COMPOSE_FILE)
    compose = Compose(files, variables)
    compose("down", "--volumes", "--remove-orphans")
    yield compose
    try:
        if request.session.testsfailed:
            request.config.stash[_COMPOSE_LOGS] = compose("logs", "--no-color")
    finally:
        compose("down", "--volumes", "--remove-orphans")


@pytest.fixture(scope="session")
def policy_repo(
    compose: Compose,
    lane: str,
    branch: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[PolicyRepo]:
    """A working copy of the policy repo on the branch the servers track."""
    home = tmp_path_factory.mktemp("policy-repo")
    if lane == "github":
        try:
            repo = GitHubPolicyRepo.clone(os.environ[DEPLOY_KEY_VARIABLE], home, branch)
            yield repo
            repo.git("push", "--quiet", "origin", "--delete", branch)
        finally:
            (home / GitHubPolicyRepo.KEY_FILE).unlink(missing_ok=True)
        return
    compose("up", "--detach", "--wait", "gitea")
    gitea = Gitea(compose)
    gitea.create_admin()
    yield gitea.create_policy_repo(home, branch)


@pytest.fixture(scope="session")
def fleet(
    compose: Compose,
    auth: OpalAuth,
    broadcaster: str,
    policy_repo: PolicyRepo,  # noqa: ARG001  # the stack starts once its policy repo exists
) -> Fleet:
    """The whole stack, up once each client has connected to a server.

    By then each client has also loaded the policy and the static data.
    """
    compose("up", "--detach", "--wait", "--wait-timeout", "300")
    running = compose("ps", "--status", "running", "--format", "{{.Service}}")
    for service in ("opal_server", "opal_client"):
        assert running.split().count(service) == len(REPLICAS), running
    fleet = Fleet(compose, auth.data_source_token, broadcaster)
    for line in (CLIENT_CONNECTED, CLIENT_GOT_POLICY, CLIENT_LOADED_STATIC_DATA):
        fleet.wait_for_each_client(line, timeout=120)
    return fleet
