import asyncio
import secrets
from functools import partial
from pathlib import Path
from typing import cast, override

import pytest
from git import Repo
from git.objects import Commit
from opal_common.git_utils.branch_tracker import last_fetch_time
from opal_common.git_utils.tests.conftest import BasicAuthGitServer, Helpers
from opal_common.sources.base_policy_source import BasePolicySource
from opal_common.sources.git_policy_source import GitPolicySource
from opal_common.tests.log_capture import capture_records, starting_with

INVALID_REPO_REMOTE_URL = "git@github.com:permitio/no_such_repo.git"


@pytest.mark.asyncio
async def test_repo_watcher_git_failed_callback(tmp_path: Path) -> None:
    """Checks that on failure to clone, the failure callback is called."""
    got_error = asyncio.Event()

    async def failure_callback(_error: Exception) -> None:
        got_error.set()

    target_path = tmp_path / "target"

    # configure the watcher to watch an invalid repo
    watcher = GitPolicySource(
        remote_source_url=INVALID_REPO_REMOTE_URL,
        local_clone_path=target_path,
        request_timeout=3,
    )
    # configure the error callback
    watcher.add_on_failure_callback(failure_callback)

    # run the watcher
    await watcher.run()

    # assert the error callback is called
    await asyncio.wait_for(got_error.wait(), 25)
    assert got_error.is_set()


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

    # assert watcher will not detect new commits when forced to check
    await watcher.check_for_changes()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(detected_new_commits.wait(), 5)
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

    # assert watcher *will* detect the new commits when forced to check
    await watcher.check_for_changes()
    await asyncio.wait_for(detected_new_commits.wait(), 5)
    assert detected_new_commits.is_set()
    # assert the expected commits are detected and passed to the callback
    assert detected_commits["old"] == prev_head
    assert detected_commits["new"] == new_expected_head

    # assert local repo was updated and again matches the state of remote repo
    assert repo.head.commit == remote_repo.head.commit == new_expected_head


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

    # run the watcher (without polling)
    await watcher.run()

    # assert watcher will not detect new commits after 6 seconds (enough for first polling check)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(detected_new_commits.wait(), 6)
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

    # assert watcher *will* detect the new commits with a few more seconds to wait
    await asyncio.wait_for(detected_new_commits.wait(), 6)
    assert detected_new_commits.is_set()
    # assert the expected commits are detected and passed to the callback
    assert detected_commits["old"] == prev_head
    assert detected_commits["new"] == new_expected_head

    # assert local repo was updated and again matches the state of remote repo
    assert repo.head.commit == remote_repo.head.commit == new_expected_head

    # stops the watcher outstanding tasks
    await watcher.stop()


@pytest.mark.asyncio
async def test_each_failed_poll_logs_one_line(tmp_path: Path) -> None:
    """A source that stays down fails every poll: none of them logs a traceback."""
    polled_twice = asyncio.Event()

    class SourceThatIsDown(BasePolicySource):
        polls = 0

        @override
        async def get_initial_policy_state_from_remote(self) -> None:
            pass

        @override
        async def _check_for_changes(self) -> None:
            self.polls += 1
            if self.polls == 2:
                polled_twice.set()
            msg = "the source is down"
            raise ConnectionError(msg)

    watcher = SourceThatIsDown("https://policy.example", tmp_path / "target", polling_interval=1)
    with capture_records() as records:
        await watcher.run()
        await asyncio.wait_for(polled_twice.wait(), 10)
        await watcher.stop()

    failures = starting_with(records.deployed, "Error occurred during polling task")
    assert [(f["level"].name, f["exception"]) for f in failures] == [("ERROR", None)] * 2
    assert "the source is down" in failures[0]["message"]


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
        await GitPolicySource(remote_source_url=url, local_clone_path=target).run()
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
        await GitPolicySource(remote_source_url=old_url, local_clone_path=target).run()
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

    Polling is off. No file of the clone's .git holds the password once the
    watcher runs, before any fetch (which, with webhooks only, may be days
    away).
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
