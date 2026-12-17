# ruff: noqa: INP001  # pytest imports these modules from their directory, not a package.
import os
import shutil
from typing import TYPE_CHECKING

import pytest
from helpers import (
    HEALTHY_PROBE_REPO,
    GiteaAdmin,
    OpalServerClient,
    compose,
    list_seeded_repos,
    worker_pids,
)
from invariants import check_invariants

if TYPE_CHECKING:
    from collections.abc import Iterator


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--boot-scopes",
        action="store",
        default="50",
        help="number of repos to seed/boot (default 50)",
    )
    parser.addoption(
        "--keep-stack",
        action="store_true",
        default=False,
        help="do not tear the compose stack down after the run",
    )


@pytest.fixture(scope="session")
def repo_count(request: pytest.FixtureRequest) -> int:
    return int(request.config.getoption("--boot-scopes"))


@pytest.fixture(scope="session")
def stack(request: pytest.FixtureRequest, repo_count: int) -> Iterator[OpalServerClient]:
    # Defense-in-depth: this docker-compose suite is already excluded from the
    # repo's default `pytest` run via `testpaths = packages` in pytest.ini, so
    # the unit-test CI matrix never collects it. If it is ever collected in an
    # environment without docker, skip cleanly instead of erroring.
    if shutil.which("docker") is None:
        pytest.skip("docker (compose) is required for the git-leak test bed")
    os.environ["REPO_COUNT"] = str(repo_count)
    # build + start infra; seed runs to completion then exits
    compose("up", "-d", "--build")
    # block until seeding sidecar has finished creating repos. compose() raises
    # (with output) if the seed container exited non-zero, so a hard seed
    # failure surfaces here rather than as a confusing later test failure.
    compose("wait", "seed")
    # Verify the seed actually produced all N repos before any test runs: a
    # partial seed would otherwise look like a server bug when the load gate
    # can't reach N. Fail loudly with the gap.
    # include the reserved probe repo the resilience test relies on, so a
    # partial seed of it is caught here too rather than as a later test failure
    expected = set(list_seeded_repos(repo_count)) | {HEALTHY_PROBE_REPO}
    present = set(GiteaAdmin().list_repos())
    missing = expected - present
    assert not missing, (
        f"seed incomplete: {len(missing)}/{repo_count} repos missing (e.g. {sorted(missing)[:5]})"
    )
    client = OpalServerClient()
    client.wait_healthy()
    yield client
    if not request.config.getoption("--keep-stack"):
        compose("down", "-v")


@pytest.fixture
def opal(stack: OpalServerClient, request: pytest.FixtureRequest) -> Iterator[OpalServerClient]:
    # The compose stack is session-scoped (one server for the whole run), but
    # scopes must not leak between tests: clone paths are keyed by repo URL, so
    # a scope left behind by one test shares a cache entry with any later test
    # using the same seeded repo and would pollute its drain assertions.
    #
    # Delete every scope the *server* currently knows (not just this client's
    # tracked set) at setup, so a scope orphaned by a prior failed test can't
    # contaminate this one; then again on teardown.
    stack.delete_all_scopes()
    # Guard the single-worker invariant the cache gates depend on: if a prior
    # opal_multiworker teardown failed to restore 1 worker, the per-process cache
    # reads would be nondeterministic here (a `== 0` drain could false-pass).
    # Fail loudly and ordering-independently rather than silently mis-measure.
    assert len(worker_pids()) == 1, (
        f"expected a single-worker stack, found workers {sorted(worker_pids())}"
    )
    pids_before = worker_pids()
    yield stack
    stack.delete_all_scopes()
    exempt_marker = request.node.get_closest_marker("invariant_exempt")
    exempt = set(exempt_marker.args) if exempt_marker else set()
    if request.node.get_closest_marker("allow_worker_restart") is None:
        assert worker_pids() == pids_before, (
            f"I5: worker pid-set changed during the test "
            f"({sorted(pids_before)} -> {sorted(worker_pids())}) — a crash/"
            f"respawn resets the caches and can fake a clean drain"
        )
    check_invariants(stack, exempt=exempt)


@pytest.fixture
def opal_multiworker(
    stack: OpalServerClient, request: pytest.FixtureRequest
) -> Iterator[OpalServerClient]:
    """opal_server reconfigured to 2 gunicorn workers, for the broadcaster test.

    The session stack is single-worker (the right call for the per-
    process cache drain assertions), but the Postgres broadcaster's
    cross-worker fan-out — the reason it is in this compose file at all
    — is only exercised with >=2 workers (references/debug-pubsub.md
    §3-4). This force-recreates opal_server with 2 workers for one test,
    then restores the single-worker stack on teardown so the cache tests
    keep their determinism. Each side starts from a clean slate: the
    recreate wipes the container's on-disk clones, and clearing scopes
    stops a leftover scope (whose clone is URL-keyed) from being re-
    cloned on boot.
    """
    os.environ["OPAL_TEST_WORKERS"] = "2"
    try:
        # --no-deps: don't bounce redis/postgres/gitea; --force-recreate: apply
        # the new worker count. No --wait (opal_server has no compose
        # healthcheck) — wait_healthy() polls the HTTP surface instead.
        compose("up", "-d", "--no-deps", "--force-recreate", "opal_server")
        stack.wait_healthy()
        stack.delete_all_scopes()
        yield stack
        # Invariants are checked here too. They were NOT before: this fixture
        # yielded and returned, so every multiworker test ran with zero
        # invariant assertions while carrying no exempt marker — reading, to an
        # auditor, as though I1-I6 held.
        #
        # NOTE on what a single stats() sample means here: /internal/...-stats
        # answers from whichever worker serves the request, so the per-process
        # memory invariants (I2/I3/I4) are checked against ONE arbitrary worker
        # of the two. That makes them sound but incomplete — a violation on the
        # other worker can be missed. I1 (disk) is process-independent and fully
        # checked. Tightening the memory side needs stats_by_pid, which
        # test_multiworker_churn_drains_every_worker already uses directly.
        stack.delete_all_scopes()
        exempt_marker = request.node.get_closest_marker("invariant_exempt")
        check_invariants(stack, exempt=set(exempt_marker.args) if exempt_marker else set())
    finally:
        os.environ["OPAL_TEST_WORKERS"] = "1"
        compose("up", "-d", "--no-deps", "--force-recreate", "opal_server")
        stack.wait_healthy()
        stack.delete_all_scopes()
        # Verify the restore actually reduced the stack back to one worker. If it
        # did not (a botched recreate), fail loudly here rather than leave a
        # 2-worker stack that would silently break later single-worker cache
        # gates' determinism.
        assert len(worker_pids()) == 1, (
            f"opal_multiworker teardown left workers {sorted(worker_pids())}, expected 1"
        )


@pytest.fixture(scope="session")
def gitea_admin(stack: OpalServerClient) -> GiteaAdmin:  # noqa: ARG001  # Gitea is up with the stack
    """Host-side Gitea admin client (depends on `stack` so Gitea is up)."""
    return GiteaAdmin()
