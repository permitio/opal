import asyncio
import os
import secrets
import shutil
import time
from functools import partial
from pathlib import Path
from typing import cast

import pytest
from git import Repo
from git.exc import GitCommandError
from git.objects import Commit
from opal_common.git_utils.branch_tracker import (
    FETCH_RECORD_NAME,
    BranchTracker,
    last_fetch_time,
)
from opal_common.git_utils.exceptions import GitFailedError
from opal_common.git_utils.repo_cloner import RepoCloner
from opal_common.git_utils.tests.conftest import BasicAuthGitServer, Helpers
from opal_common.monitoring import metrics
from opal_common.sources.git_policy_source import GitPolicySource
from opal_common.tests.loop_clock import LoopClock
from tenacity import stop_after_attempt


@pytest.mark.asyncio
async def test_repo_watcher_git_failed_callback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Checks that on failure to clone, the failure callback is called."""
    monkeypatch.setattr(RepoCloner, "DEFAULT_RETRY_CONFIG", {"stop": stop_after_attempt(1)})
    errors: list[Exception] = []

    async def failure_callback(error: Exception) -> None:
        errors.append(error)

    # configure the watcher to watch a repo that does not exist
    watcher = GitPolicySource(
        remote_source_url=str(tmp_path / "no_such_repo"),
        local_clone_path=tmp_path / "target",
    )
    # configure the error callback
    watcher.add_on_failure_callback(failure_callback)

    # run the watcher, which tells the callback before it returns
    await watcher.run()

    # assert the error callback is called, with git's error
    [error] = errors
    assert isinstance(error, GitFailedError)
    assert "no_such_repo" in str(error)


@pytest.mark.asyncio
async def test_repo_watcher_detect_new_commits_with_manual_trigger(
    local_repo: Repo,
    tmp_path: Path,
    helpers: Helpers,
) -> None:
    """Test watcher can detect new commits on a manual trigger to check for changes.

    It calls the add_on_new_policy_callback() callback.
    """
    # start with preconfigured repos
    remote_repo: Repo = local_repo  # the 'origin' repo (also a local test repo)

    detected_new_commits = asyncio.Event()
    detected_commits: dict[str, Commit | None] = {"old": None, "new": None}

    async def new_commits_callback(
        commits: dict[str, Commit | None], old: Commit, new: Commit
    ) -> None:
        commits["old"] = old
        commits["new"] = new
        detected_new_commits.set()

    target_path = tmp_path / "target_manual_trigger"

    # configure the watcher with a valid local repo (our test repo)
    # the returned repo will track the local remote repo
    watcher = GitPolicySource(
        remote_source_url=str(remote_repo.working_dir), local_clone_path=target_path
    )
    # configure the error callback
    watcher.add_on_new_policy_callback(partial(new_commits_callback, detected_commits))

    # run the watcher (without polling)
    await watcher.run()

    # assert watcher will not detect new commits when forced to check: the check tells the
    # callbacks before it returns
    await watcher.check_for_changes()
    assert not detected_new_commits.is_set()
    assert detected_commits["old"] is None
    assert detected_commits["new"] is None

    # make sure tracked repo and remote repo have the same head
    assert watcher._tracker is not None
    repo: Repo = watcher._tracker.repo
    assert repo.head.commit == remote_repo.head.commit

    prev_head = cast(Commit, repo.head.commit)

    # create new file commit on the remote repo
    helpers.create_new_file_commit(remote_repo, Path(remote_repo.working_dir) / "2.txt")
    # now the remote repo head is different
    assert remote_repo.head.commit != repo.head.commit

    new_expected_head = cast(Commit, remote_repo.head.commit)

    # assert watcher *will* detect the new commits when forced to check (the check may join
    # the source's own one, which waits for the clone and starts after the commit)
    await watcher.check_for_changes()
    await asyncio.wait_for(detected_new_commits.wait(), 30)
    assert detected_new_commits.is_set()
    # assert the expected commits are detected and passed to the callback
    assert detected_commits["old"] == prev_head
    assert detected_commits["new"] == new_expected_head

    # assert local repo was updated and again matches the state of remote repo
    assert repo.head.commit == remote_repo.head.commit == new_expected_head

    # stops the watcher outstanding tasks
    await watcher.stop()


@pytest.mark.asyncio
async def test_repo_watcher_detect_new_commits_with_polling(
    local_repo: Repo,
    tmp_path: Path,
    helpers: Helpers,
) -> None:
    """Test watcher can detect new commits on a manual trigger to check for changes.

    It calls the add_on_new_policy_callback() callback.
    """
    # start with preconfigured repos
    remote_repo: Repo = local_repo  # the 'origin' repo (also a local test repo)

    detected_new_commits = asyncio.Event()
    detected_commits: dict[str, Commit | None] = {"old": None, "new": None}

    async def new_commits_callback(
        commits: dict[str, Commit | None], old: Commit, new: Commit
    ) -> None:
        commits["old"] = old
        commits["new"] = new
        detected_new_commits.set()

    target_path = tmp_path / "target_polling"

    # configure the watcher with a valid local repo (our test repo)
    # the returned repo will track the test remote, not a real remote
    watcher = GitPolicySource(
        remote_source_url=str(remote_repo.working_dir),
        local_clone_path=target_path,
        polling_interval=3,  # every 3 seconds do a pull to try and detect changes
    )
    # configure the error callback
    watcher.add_on_new_policy_callback(partial(new_commits_callback, detected_commits))

    clock = LoopClock()
    await watcher.run()

    # assert watcher will not detect new commits by its check at the start and its first poll
    async with asyncio.timeout(30):
        await watcher._check_ended.wait()
    clock.advance(3)
    async with asyncio.timeout(30):
        await watcher._check_ended.wait()
    assert not detected_new_commits.is_set()
    assert detected_commits["old"] is None
    assert detected_commits["new"] is None

    # make sure tracked repo and remote repo have the same head
    assert watcher._tracker is not None
    repo: Repo = watcher._tracker.repo
    assert repo.head.commit == remote_repo.head.commit

    prev_head = cast(Commit, repo.head.commit)

    # create new file commit on the remote repo
    helpers.create_new_file_commit(remote_repo, Path(remote_repo.working_dir) / "2.txt")
    # now the remote repo head is different
    assert remote_repo.head.commit != repo.head.commit

    new_expected_head = cast(Commit, remote_repo.head.commit)

    # assert watcher *will* detect the new commits by its next poll
    clock.advance(3)
    async with asyncio.timeout(30):
        await detected_new_commits.wait()
    assert detected_new_commits.is_set()
    # assert the expected commits are detected and passed to the callback
    assert detected_commits["old"] == prev_head
    assert detected_commits["new"] == new_expected_head

    # assert local repo was updated and again matches the state of remote repo
    assert repo.head.commit == remote_repo.head.commit == new_expected_head

    # stops the watcher outstanding tasks
    await watcher.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", ["index", "count"])
async def test_repo_watcher_tracks_a_branch_named_like_a_list_attribute(
    local_repo: Repo, tmp_path: Path, helpers: Helpers, branch: str
) -> None:
    """A policy branch named like a method of Python's list (``index``).

    It is cloned, tracked and pulled as that branch.
    """
    local_repo.git.switch("-c", branch)
    helpers.create_new_file_commit(local_repo, Path(local_repo.working_dir) / "on-branch.txt")
    local_repo.git.switch("master")
    failures: list[Exception] = []
    updates: list[tuple[Commit, Commit]] = []

    async def on_failure(e: Exception) -> None:
        failures.append(e)

    async def on_new_policy(old: Commit, new: Commit) -> None:
        updates.append((old, new))

    watcher = GitPolicySource(
        remote_source_url=str(local_repo.working_dir),
        local_clone_path=tmp_path / "target",
        branch_name=branch,
    )
    watcher.add_on_failure_callback(on_failure)
    watcher.add_on_new_policy_callback(on_new_policy)
    await watcher.run()
    first = local_repo.heads[branch].commit
    local_repo.git.switch(branch)
    helpers.create_new_file_commit(local_repo, Path(local_repo.working_dir) / "2.txt")

    await watcher.check_for_changes()

    assert failures == []
    assert watcher._tracker is not None
    repo: Repo = watcher._tracker.repo
    assert repo.active_branch.name == branch
    assert updates == [(first, local_repo.head.commit)]
    assert repo.head.commit == local_repo.head.commit
    await watcher.stop()


async def _make_clone(url: str, target: str) -> None:
    """The clone that a watcher of ``url`` leaves at ``target``."""
    watcher = GitPolicySource(remote_source_url=url, local_clone_path=target)
    await watcher.run()
    await watcher.stop()


async def _restart_and_pull(
    url: str, target: str, local_repo: Repo, helpers: Helpers
) -> tuple[list[Exception], list[tuple[Commit, Commit]], Commit]:
    """Start a watcher of ``url`` on the clone at ``target``, as a restarted server does.

    Then commit to ``local_repo`` and check for changes: the failures and the
    policy updates the watcher reported, and the commit it started at.
    """
    failures: list[Exception] = []
    updates: list[tuple[Commit, Commit]] = []

    async def on_failure(e: Exception) -> None:
        failures.append(e)

    async def on_new_policy(old: Commit, new: Commit) -> None:
        updates.append((old, new))

    before = cast(Commit, local_repo.head.commit)
    restarted = GitPolicySource(remote_source_url=url, local_clone_path=target)
    restarted.add_on_failure_callback(on_failure)
    restarted.add_on_new_policy_callback(on_new_policy)
    await restarted.run()
    if not failures:
        helpers.create_new_file_commit(local_repo, Path(local_repo.working_dir) / "2.txt")
        await restarted.check_for_changes()
    await restarted.stop()
    return failures, updates, before


@pytest.mark.parametrize("made_by", ["this-release", "an-earlier-release"])
@pytest.mark.asyncio
async def test_a_restarted_watcher_takes_its_clone_of_a_url_with_credentials(
    basic_auth_git_server: BasicAuthGitServer,
    local_repo: Repo,
    tmp_path: Path,
    helpers: Helpers,
    made_by: str,
) -> None:
    """A watcher started again on the clone of a URL with a user and password.

    One it made, whose remote keeps the URL without them, or one an earlier
    release made, whose remote keeps the URL with them. The clone is the
    URL's, the watcher pulls through it with them, and after the pull no file
    of the clone's .git holds them.
    """
    server = basic_auth_git_server
    url = server.url("myrepo", f"{server.user}:{server.password}")
    target = str(tmp_path / "target")
    if made_by == "this-release":
        await _make_clone(url, target)
    else:
        Repo.clone_from(url, target)
        git_dir = Path(target) / ".git"
        assert helpers.files_holding(git_dir, server.password) == ["config"]

    failures, updates, before = await _restart_and_pull(url, target, local_repo, helpers)

    assert failures == []
    assert updates == [(before, local_repo.head.commit)]
    assert helpers.files_holding(Path(target) / ".git", server.password) == []


@pytest.mark.parametrize("made_by", ["this-release", "an-earlier-release"])
@pytest.mark.asyncio
async def test_a_restarted_watcher_given_a_new_password_takes_its_clone(
    basic_auth_git_server: BasicAuthGitServer,
    local_repo: Repo,
    tmp_path: Path,
    helpers: Helpers,
    made_by: str,
) -> None:
    """A watcher started again on the clone of a URL with a user and password.

    That is after the password changed on the server and in the URL (a token
    rotated, say, at the upgrade). The clone it made, whose remote keeps
    neither password, or the one an earlier release made, whose remote keeps
    the old one, is the new URL's. The watcher pulls through it with the new
    password, and no file of the clone's .git holds either.
    """
    server = basic_auth_git_server
    target = str(tmp_path / "target")
    old_url = server.url("myrepo", f"{server.user}:{server.password}")
    if made_by == "this-release":
        await _make_clone(old_url, target)
    else:
        Repo.clone_from(old_url, target)
    old_password = server.password
    server.password = secrets.token_urlsafe(16)
    new_url = server.url("myrepo", f"{server.user}:{server.password}")

    failures, updates, before = await _restart_and_pull(new_url, target, local_repo, helpers)

    assert failures == []
    assert updates == [(before, local_repo.head.commit)]
    for password in (old_password, server.password):
        assert helpers.files_holding(Path(target) / ".git", password) == []


@pytest.mark.asyncio
async def test_each_check_sends_the_age_of_the_last_fetch(
    local_repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed check too: the age grows for as long as no fetch succeeds."""
    ages: list[float] = []

    def gauge(metric: str, value: float, _tags: dict[str, str] | None = None) -> None:
        assert metric == "opal_server.policy_repo.fetch_age_seconds"
        ages.append(value)

    monkeypatch.setattr(metrics, "gauge", gauge)
    once = {"stop": stop_after_attempt(1), "reraise": True}
    monkeypatch.setattr(BranchTracker, "DEFAULT_RETRY_CONFIG", once)
    target = tmp_path / "target"
    remote = Path(local_repo.working_dir)
    source = GitPolicySource(remote_source_url=str(remote), local_clone_path=target)
    await source.get_initial_policy_state_from_remote()  # run() would check by itself too
    hour_ago = time.time() - 3600
    os.utime(target / ".git" / FETCH_RECORD_NAME, (hour_ago, hour_ago))

    away = shutil.move(remote, tmp_path / "away")
    with pytest.raises(GitCommandError):
        await source.check_for_changes()
    assert len(ages) == 1
    assert ages[0] >= 3600

    shutil.move(away, remote)
    await source.check_for_changes()
    assert len(ages) == 2
    assert 0 <= ages[1] < 3600


@pytest.mark.parametrize("rotated", [False, True], ids=["its password", "a new one"])
@pytest.mark.asyncio
async def test_a_started_watcher_takes_the_credentials_out_of_an_earlier_release_clone(
    basic_auth_git_server: BasicAuthGitServer,
    tmp_path: Path,
    helpers: Helpers,
    *,
    rotated: bool,
) -> None:
    """A watcher started on the clone an earlier release made of a URL with a user and password.

    No file of the clone's .git holds the password once the watcher runs,
    before any fetch (which fails while the remote is down).
    """
    server = basic_auth_git_server
    target = str(tmp_path / "target")
    old_password = server.password
    Repo.clone_from(server.url("myrepo", f"{server.user}:{server.password}"), target)
    if rotated:
        server.password = secrets.token_urlsafe(16)
    url = server.url("myrepo", f"{server.user}:{server.password}")
    failures: list[Exception] = []

    async def on_failure(e: Exception) -> None:
        failures.append(e)

    watcher = GitPolicySource(remote_source_url=url, local_clone_path=target)
    watcher.add_on_failure_callback(on_failure)
    await watcher.run()

    git_dir = Path(target) / ".git"
    assert failures == []
    assert last_fetch_time(str(git_dir)) is None
    for password in {old_password, server.password}:
        assert helpers.files_holding(git_dir, password) == []
    await watcher.stop()
