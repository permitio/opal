"""Start-state tests: what the server boots INTO (S2-S7 in the design spec).

The cold-empty start (S1) is covered by test_boot.py.
"""

import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pytest
from helpers import (
    HEALTHY_PROBE_REPO,
    SYNC_PASS_ENDED,
    OpalServerClient,
    compose,
    gitea_repo_url,
    list_seeded_repos,
    make_repo_unreachable,
    server_log_count,
    wait_until,
)
from invariants import clone_dirs, source_id


def _clone_log_count() -> int:
    return server_log_count("Cloning repo")


@pytest.mark.timeout(900)
@pytest.mark.allow_worker_restart
def test_warm_boot_reuses_clones(opal: OpalServerClient, repo_count: int) -> None:
    """A restart with intact clones must serve without re-cloning (S2)."""
    n = min(repo_count, 10)
    for i, repo in enumerate(list_seeded_repos(n)):
        opal.put_scope(f"warm-{i}", gitea_repo_url(repo))
    for i in range(n):
        assert wait_until(
            lambda i=i: opal.get_scope_policy(f"warm-{i}").status_code == 200,
            timeout=600,
        ), f"warm-{i} never served before the restart"

    clones_before = _clone_log_count()
    passes_before = server_log_count(SYNC_PASS_ENDED)
    compose("restart", "opal_server")
    opal.wait_healthy()

    for i in range(n):
        assert wait_until(
            lambda i=i: opal.get_scope_policy(f"warm-{i}").status_code == 200,
            timeout=300,
        ), f"warm-{i} not served after warm restart"
    # The new leader's first pass is the last sync of a boot.
    assert wait_until(lambda: server_log_count(SYNC_PASS_ENDED) > passes_before, timeout=300), (
        "the leader's first sync pass never ended after the warm restart"
    )
    assert _clone_log_count() == clones_before, (
        "warm boot re-cloned instead of reusing the on-disk clones"
    )


@pytest.mark.timeout(900)
def test_corrupt_clone_recovers_without_clone_loop(opal: OpalServerClient) -> None:
    """S3/T7: a clone's object store emptied in place under a warm handle must recover.

    S3/T7: emptying a clone's object store in place (objects/ kept as an
    empty dir, so pygit2.discover_repository still finds the repo) while the
    server holds a warm cached handle must be detected as invalid (gutted
    object store: refs intact, head object unreadable) and recover through
    the invalid-repo branch with exactly one re-clone — no serve-500s-
    forever wedge and no re-clone loop.
    """
    repo = list_seeded_repos(3)[2]
    opal.put_scope("dirty", gitea_repo_url(repo))
    assert wait_until(lambda: opal.get_scope_policy("dirty").status_code == 200, timeout=300)

    invalid_before = server_log_count("Replacing invalid repo")

    # empty the object store's CONTENTS in place, keeping the objects/ dir
    # itself so discover_repository still resolves the repo; the server keeps
    # its cached pygit2 handle (warm cache) — the gutted-object-store case
    # (deleting the objects/ node instead would route recovery through the
    # repo-not-found -> _clone() branch and never touch the cached handle)
    compose(
        "exec",
        "-T",
        "opal_server",
        "sh",
        "-c",
        'for d in /opal/git_sources/*/; do rm -rf "$d/.git/objects"/*; done',
    )
    opal.refresh_all()

    assert wait_until(
        lambda: server_log_count("Replacing invalid repo") > invalid_before, timeout=300
    ), (
        "recovery did not take the invalid-repo (warm cached handle) branch — "
        "the corruption failed to exercise the Bug A path"
    )
    assert wait_until(lambda: opal.get_scope_policy("dirty").status_code == 200, timeout=300), (
        "scope never recovered after clone corruption"
    )

    # A server that still took the clone for invalid would clone it in every pass.
    clones_1 = _clone_log_count()
    opal.refresh_all_and_wait()
    clones_2 = _clone_log_count()
    assert clones_2 == clones_1, (
        f"re-clone loop: clone count kept growing after recovery ({clones_1} -> {clones_2})"
    )


def _orphan_sweeps(outcome: str) -> int:
    """How many looks of the orphan sweep the server logged with ``outcome``."""
    return compose("logs", "--no-log-prefix", "opal_server").stdout.count(f"outcome {outcome} (")


def _give_clones_to_the_server() -> None:
    """``compose cp`` writes what it copies in as root.

    The server (uid 1000) could not remove a clone owned by root.
    """
    compose(
        "exec",
        "-T",
        "-u",
        "root",
        "opal_server",
        "chown",
        "-R",
        "opal:opal",
        "/opal/git_sources",
    )


@contextmanager
def _server_with(opal: OpalServerClient, **env: str) -> Generator[None]:
    """opal_server recreated with these OPAL_TEST_* knobs, and recreated as it was afterwards.

    The compose file reads the knobs. A recreate wipes the container's fs,
    the clones included. The knobs are restored even when the first recreate
    or health wait fails, so no later test runs with them.
    """
    before = {key: os.environ.get(key) for key in env}
    try:
        os.environ.update(env)
        compose("up", "-d", "--no-deps", "--force-recreate", "opal_server")
        opal.wait_healthy()
        yield
    finally:
        for key, value in before.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        compose("up", "-d", "--no-deps", "--force-recreate", "opal_server")
        opal.wait_healthy()


# Real time on purpose: the sweep looks on the server's own timer, in its container.
_SWEEP_ON = {"OPAL_TEST_ORPHAN_SWEEP_INTERVAL": "10"}


@pytest.mark.timeout(900)
@pytest.mark.allow_worker_restart
# I1 is exempt for the sweep's timing only: the fake dir goes within two looks
# (10s apart in this test's container), not by the teardown check.
@pytest.mark.invariant_exempt("I1")
def test_orphan_clone_dir_is_reclaimed(opal: OpalServerClient) -> None:
    """Gate for the orphan sweep: a clone dir no stored scope uses goes after two looks.

    The sweep (OPAL_SCOPES_ORPHAN_SWEEP_INTERVAL) is on for this test's
    container only, and the two looks are an interval apart.

    The live scope's clone beside it keeps the unused share at 0.5,
    which the default OPAL_SCOPES_ORPHAN_SWEEP_MAX_SHARE allows, and
    stays.
    """
    fake_sid = "f" * 64 + "-0"
    url = gitea_repo_url(list_seeded_repos(1)[0])
    with _server_with(opal, **_SWEEP_ON):
        opal.put_scope("orphan-live", url)
        assert wait_until(
            lambda: opal.get_scope_policy("orphan-live").status_code == 200,
            timeout=300,
        ), "orphan-live never served"
        live = clone_dirs()
        assert source_id(url) in live, f"orphan-live's clone is not on disk: {sorted(live)}"
        removals = _orphan_sweeps("removed")
        compose(
            "exec",
            "-T",
            "opal_server",
            "sh",
            "-c",
            f"mkdir -p /opal/git_sources/{fake_sid} && touch /opal/git_sources/{fake_sid}/junk",
        )
        assert wait_until(lambda: fake_sid not in clone_dirs(), timeout=60), (
            "orphan clone dir never reclaimed by the orphan sweep"
        )
        # The sweep may remove the dir before a read after the mkdir sees it: its log shows the
        # dir was there.
        assert wait_until(lambda: _orphan_sweeps("removed") > removals, timeout=60), (
            "the orphan sweep logged no removal: the unused clone dir was not made"
        )
        assert clone_dirs() >= live, "the sweep removed a live scope's clone"
        assert opal.get_scope_policy("orphan-live").status_code == 200


@pytest.mark.timeout(1500)
@pytest.mark.allow_worker_restart
@pytest.mark.invariant_exempt("I1")
def test_redis_wiped_boot_refuses_to_reclaim_clones(opal: OpalServerClient, tmp_path: Path) -> None:
    """After a scope-store wipe the store lists no scope.

    That looks the same as a store pointed at the wrong database: the orphan
    sweep refuses (clones kept, outcome refused on every look) until a person
    raises OPAL_SCOPES_ORPHAN_SWEEP_MAX_SHARE to 1.0; then the clones go.
    """
    url = gitea_repo_url(list_seeded_repos(1)[0])
    try:
        with _server_with(opal, **_SWEEP_ON):
            opal.put_scope("wipe-0", url)
            assert wait_until(
                lambda: opal.get_scope_policy("wipe-0").status_code == 200,
                timeout=300,
            ), "wipe-0 never served before the wipe"
            compose("stop", "opal_server")
            compose("exec", "-T", "redis", "redis-cli", "FLUSHALL")
            compose("start", "opal_server")
            opal.wait_healthy()
            wiped = clone_dirs()
            assert source_id(url) in wiped, (
                f"the wiped scope's clone is gone before any look: {sorted(wiped)}"
            )
            refused = _orphan_sweeps("refused")
            assert wait_until(lambda: _orphan_sweeps("refused") >= refused + 3, timeout=120), (
                "the orphan sweep did not refuse three looks in a row after the wipe"
            )
            assert clone_dirs() == wiped, "a refused sweep removed clones"
            # A person decides the scopes really are gone: the share goes to
            # 1.0. The recreate wipes the fs, so the clones go back by hand.
            compose("cp", "opal_server:/opal/git_sources", str(tmp_path / "saved"))
            with _server_with(opal, OPAL_TEST_ORPHAN_SWEEP_MAX_SHARE="1.0"):
                removals = _orphan_sweeps("removed")
                compose(
                    "cp",
                    str(tmp_path / "saved") + "/.",
                    "opal_server:/opal/git_sources",
                )
                _give_clones_to_the_server()
                assert wait_until(lambda: clone_dirs() == set(), timeout=60), (
                    "clones of the wiped scope store not reclaimed at a share of "
                    f"1.0: {sorted(clone_dirs())[:5]}"
                )
                # The sweep may remove them before a read after the copy sees them: its log
                # shows they came back.
                assert wait_until(lambda: _orphan_sweeps("removed") > removals, timeout=60), (
                    f"the saved clones did not come back: the sweep removed none of {sorted(wiped)}"
                )
    finally:
        opal.hard_reset()
        # hard_reset never touches git_sources/, and post-FLUSHALL no scope
        # record exists to route a DELETE's rmtree at the leftover clone —
        # remove it explicitly so later tests' I1 stays meaningful. The scope
        # store is empty here, so a blanket clean is safe.
        compose(
            "exec",
            "-T",
            "opal_server",
            "sh",
            "-c",
            "rm -rf /opal/git_sources/*",
        )


@pytest.mark.timeout(1200)
@pytest.mark.allow_worker_restart
@pytest.mark.invariant_exempt("I1")
def test_boot_with_unreachable_remotes_still_serves_healthy(opal: OpalServerClient) -> None:
    """Gate for PR3's fetch timeout; green since it landed.

    Boot-time cousin of the offline gate: without the timeout, unreachable
    remotes present at boot hang the preload/first-sync clones and starve the
    executor, so a healthy scope can't serve.
    """
    for i in range(10):
        opal.put_scope(f"down-{i}", make_repo_unreachable(f"down-{i}-repo"))
    opal.put_scope("boot-healthy", gitea_repo_url(HEALTHY_PROBE_REPO))
    try:
        compose("restart", "opal_server")
        opal.wait_healthy(timeout=300)
        assert wait_until(
            lambda: opal.get_scope_policy("boot-healthy").status_code == 200,
            timeout=300,
        ), "healthy scope starved at boot by unreachable remotes (PR3 gate)"
    finally:
        opal.hard_reset()
        # hard_reset flushes Redis but never touches git_sources/ — the
        # blackhole scopes' partial clone dirs would poison later tests' I1
        # checks. The scope store is empty post-reset, so a blanket clean is
        # safe. (Same rationale as test_redis_wiped_boot_refuses_to_reclaim_clones.)
        compose(
            "exec",
            "-T",
            "opal_server",
            "sh",
            "-c",
            "rm -rf /opal/git_sources/*",
        )
