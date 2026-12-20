import math
import os
import time
from pathlib import Path
from typing import cast

import pytest
from git import GitCommandError, Repo
from git.objects.commit import Commit
from opal_common.config import opal_common_config
from opal_common.git_utils.branch_tracker import (
    FETCH_RECORD_NAME,
    BranchTracker,
    last_fetch_time,
)
from opal_common.git_utils.clone_git import CloneGit
from opal_common.git_utils.exceptions import GitFailedError
from opal_common.git_utils.tests.conftest import BasicAuthGitServer, Helpers
from opal_common.monitoring import metrics
from opal_common.tests.log_capture import CapturedRecords, capture_records
from tenacity import stop_after_attempt

_NO_RETRY = {"stop": stop_after_attempt(1), "reraise": True}


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, str] | None]]:
    """The metrics the test increments."""
    calls: list[tuple[str, dict[str, str] | None]] = []
    monkeypatch.setattr(metrics, "increment", lambda name, tags=None: calls.append((name, tags)))
    return calls


def _rewritten_lines(captured: CapturedRecords) -> list[str]:
    return [
        r["message"]
        for r in captured.deployed
        if r["level"].name == "WARNING" and "rewritten" in r["message"]
    ]


def _record(repo: Repo) -> Path:
    return Path(repo.git_dir) / FETCH_RECORD_NAME


def _dated_an_hour_ago(repo: Repo) -> int:
    hour_ago = int(time.time()) - 3600
    _record(repo).touch()
    os.utime(_record(repo), (hour_ago, hour_ago))
    return hour_ago


def test_pull_with_no_changes(local_repo_clone: Repo) -> None:
    """Test pulling when there are no changes on the remote repo.

    The pull still dates the fetch record, which GET /policy reads to
    tell how recently the clone saw the remote's branch.
    """
    repo: Repo = local_repo_clone  # local repo, cloned from another local repo

    tracker = BranchTracker(repo=repo)
    latest_commit = cast(Commit, repo.head.commit)
    assert latest_commit == tracker.latest_commit == tracker.prev_commit
    _dated_an_hour_ago(repo)
    before = math.floor(time.time())

    has_changes, prev, latest = tracker.pull()  # pulls from origin

    assert has_changes is False
    assert latest_commit == prev == latest
    fetched_at = last_fetch_time(repo.git_dir)
    assert fetched_at is not None
    assert fetched_at >= before


def test_pull_with_new_commits(
    local_repo: Repo,
    local_repo_clone: Repo,
    helpers: Helpers,
    counted: list[tuple[str, dict[str, str] | None]],
) -> None:
    """Test pulling when there are changes (new commits) on the remote repo.

    The pull dates the fetch record, and new commits on top of the
    clone's are not reported as a rewritten history.
    """
    remote_repo: Repo = local_repo  # local repo, the 'origin' remote of 'local_repo_clone'
    repo: Repo = local_repo_clone  # local repo, cloned from 'local_repo'

    tracker = BranchTracker(repo=repo)
    most_recent_commit_before_pull = cast(Commit, repo.head.commit)

    assert most_recent_commit_before_pull == tracker.latest_commit == tracker.prev_commit

    # create new file commit on the remote repo
    helpers.create_new_file_commit(remote_repo, Path(remote_repo.working_dir) / "2.txt")

    # now the remote repo head is different
    assert remote_repo.head.commit != repo.head.commit
    # and our branch tracker does not know it yet
    assert remote_repo.head.commit != tracker.latest_commit
    _dated_an_hour_ago(repo)
    before = math.floor(time.time())

    with capture_records() as captured:
        has_changes, prev, latest = tracker.pull()  # pulls from origin

    assert has_changes is True
    assert prev != latest
    assert most_recent_commit_before_pull == prev
    assert remote_repo.head.commit == repo.head.commit == latest == tracker.latest_commit
    fetched_at = last_fetch_time(repo.git_dir)
    assert fetched_at is not None
    assert fetched_at >= before
    assert _rewritten_lines(captured) == []
    assert counted == []


def test_tracked_branch_does_not_exist(local_repo: Repo) -> None:
    """Test that branch tracker throws when branch does not exist."""
    with pytest.raises(GitFailedError):
        BranchTracker(local_repo, branch_name="no_such_branch")


@pytest.mark.parametrize("remote_name", ["not_a_remote", "index", "count"])
def test_tracked_remote_does_not_exist(local_repo_clone: Repo, remote_name: str) -> None:
    """Test that branch tracker throws when remote does not exist."""
    tracker = BranchTracker(local_repo_clone, remote_name=remote_name)
    with pytest.raises(GitFailedError):
        _ = tracker.tracked_remote
    with pytest.raises(GitFailedError):
        tracker.pull()


@pytest.mark.parametrize("new_commit", [True, False], ids=["replaced", "dropped"])
def test_pull_follows_a_branch_whose_history_was_rewritten(
    local_repo: Repo,
    local_repo_clone: Repo,
    helpers: Helpers,
    counted: list[tuple[str, dict[str, str] | None]],
    *,
    new_commit: bool,
) -> None:
    """A force push that replaces the branch's last commit, or drops it.

    The clone takes the remote's history, the change is reported, one WARNING
    names the old and the new head, and the rewrite is counted.
    """
    remote_repo: Repo = local_repo
    repo: Repo = local_repo_clone
    tracker = BranchTracker(repo=repo, retry_config=_NO_RETRY)
    before = cast(Commit, repo.head.commit)
    remote_repo.git.reset("--hard", "HEAD~1")
    if new_commit:
        helpers.create_new_file_commit(remote_repo, Path(remote_repo.working_dir) / "replaced.txt")
    rewritten = cast(Commit, remote_repo.head.commit)

    with capture_records() as captured:
        has_changes, prev, latest = tracker.pull()

    assert has_changes is True
    assert prev == before
    assert latest == rewritten == repo.head.commit == tracker.latest_commit
    assert not repo.is_dirty(untracked_files=False)
    lines = _rewritten_lines(captured)
    assert len(lines) == 1, lines
    assert before.hexsha in lines[0]
    assert rewritten.hexsha in lines[0]
    assert counted == [("opal_server.policy_repo.history_rewritten", None)]

    assert tracker.pull() == (False, rewritten, rewritten)
    assert len(counted) == 1


def test_pull_of_a_branch_gone_from_the_remote_fails_and_keeps_the_clone(
    local_repo: Repo, local_repo_clone: Repo
) -> None:
    tracker = BranchTracker(repo=local_repo_clone, retry_config=_NO_RETRY)
    before = local_repo_clone.head.commit
    hour_ago = _dated_an_hour_ago(local_repo_clone)
    local_repo.git.branch("-m", "master", "renamed")

    with pytest.raises(GitCommandError):
        tracker.pull()

    assert local_repo_clone.head.commit == before == tracker.latest_commit
    assert last_fetch_time(local_repo_clone.git_dir) == hour_ago


@pytest.mark.parametrize("branch", ["--orphan=x", "-b", "-", "x~1", "x..y", "@{-1}", "HEAD", ""])
def test_a_branch_git_takes_for_no_branch_is_refused_before_checkout(
    local_repo_clone: Repo, branch: str
) -> None:
    """A name git takes for no branch: the tracker refuses it, and the clone is left as it was.

    That is an option (git checkout would take ``--orphan=x`` for one, and make
    an orphan branch), a revision expression or another name git
    check-ref-format --branch refuses.
    """
    repo = local_repo_clone
    head, branches = repo.head.commit, sorted(h.name for h in repo.heads)

    with pytest.raises(GitFailedError) as info:
        BranchTracker(repo, branch_name=branch, retry_config=_NO_RETRY)

    assert "not a branch name" in str(info.value.__cause__)

    assert repo.head.commit == head
    assert sorted(h.name for h in repo.heads) == branches
    assert not repo.head.is_detached
    assert repo.active_branch.name == "master"


def test_a_branch_named_like_a_file_is_checked_out_as_the_branch(local_repo: Repo) -> None:
    """``git checkout rbac.rego`` alone could restore the file rbac.rego.

    The branch of that name is checked out instead.
    """
    local_repo.create_head("rbac.rego")
    clone = local_repo.clone(Path(local_repo.working_dir).parent / "c2")
    clone.create_head("rbac.rego", clone.remotes.origin.refs["rbac.rego"])

    tracker = BranchTracker(clone, branch_name="rbac.rego", retry_config=_NO_RETRY)

    assert clone.active_branch.name == "rbac.rego"
    assert tracker.latest_commit == clone.heads["rbac.rego"].commit


def _clone_on_branch(local_repo: Repo, branch: str) -> Repo:
    """Put ``local_repo`` on a new branch ``branch`` (from master), then clone it.

    The clone's local branch is ``branch``.
    """
    local_repo.git.switch("-c", branch)
    return local_repo.clone(Path(local_repo.working_dir).parent / "clone")


@pytest.mark.parametrize("branch", ["index", "count", "__class__", "main", "feature/policies"])
def test_a_branch_named_like_a_list_attribute_is_tracked_as_the_branch(
    local_repo: Repo, helpers: Helpers, branch: str
) -> None:
    """The clone's branches are a list.

    A branch named like one of the list's attributes (``index``, ``count``) is
    the branch, not the attribute.
    """
    clone = _clone_on_branch(local_repo, branch)

    tracker = BranchTracker(clone, branch_name=branch, retry_config=_NO_RETRY)

    assert tracker.tracked_branch.name == branch
    assert tracker.latest_commit == clone.head.commit == local_repo.head.commit
    helpers.create_new_file_commit(local_repo, Path(local_repo.working_dir) / "2.txt")
    has_changes, _, latest = tracker.pull()
    assert has_changes is True
    assert latest == local_repo.head.commit == clone.head.commit


@pytest.mark.parametrize("remote", ["index", "count", "upstream"])
def test_a_remote_named_like_a_list_attribute_is_fetched_as_the_remote(
    local_repo: Repo, helpers: Helpers, remote: str
) -> None:
    clone = local_repo.clone(Path(local_repo.working_dir).parent / "clone", origin=remote)
    tracker = BranchTracker(clone, remote_name=remote, retry_config=_NO_RETRY)
    helpers.create_new_file_commit(local_repo, Path(local_repo.working_dir) / "2.txt")

    has_changes, _, latest = tracker.pull()

    assert tracker.tracked_remote.name == remote
    assert has_changes is True
    assert latest == local_repo.head.commit == clone.head.commit


@pytest.mark.parametrize("branch", ["index", "count", "main"])
def test_a_pull_after_the_tracked_branch_is_gone_from_the_clone_fails_as_git(
    local_repo: Repo, branch: str
) -> None:
    clone = _clone_on_branch(local_repo, branch)
    tracker = BranchTracker(clone, branch_name=branch, retry_config=_NO_RETRY)
    clone.git.switch("-c", "other")
    clone.git.branch("-D", branch)

    with pytest.raises(GitFailedError):
        tracker.pull()


def test_a_pull_over_ssh_with_a_known_hosts_setting_ssh_cannot_use_fails_as_git(
    local_repo_clone: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The setting went bad after the clone (the file was removed).

    The pull fails as any git failure, with an ERROR that names the setting,
    and git is not run.
    """
    monkeypatch.setattr(opal_common_config, "GIT_SSH_KEY_FILE", str(tmp_path / "keys" / "key"))
    tracker = BranchTracker(repo=local_repo_clone, ssh_key="fake key a")
    local_repo_clone.remotes.origin.set_url("git@git.example.test:org/policy.git")
    monkeypatch.setattr(opal_common_config, "GIT_SSH_KNOWN_HOSTS", str(tmp_path / "missing"))
    run: list[tuple[object, ...]] = []
    monkeypatch.setattr(CloneGit, "run", lambda *a, **_k: run.append(a))

    with capture_records() as captured, pytest.raises(GitFailedError):
        tracker.pull()

    errors = [r["message"] for r in captured.emitted if r["level"].name == "ERROR"]
    assert any("GIT_SSH_KNOWN_HOSTS" in e for e in errors), errors
    assert run == []


@pytest.mark.parametrize("given", [True, False], ids=["url-given", "url-of-the-clone"])
def test_a_pull_takes_the_credential_out_of_a_clone_that_keeps_it(
    basic_auth_git_server: BasicAuthGitServer,
    local_repo: Repo,
    tmp_path: Path,
    helpers: Helpers,
    *,
    given: bool,
) -> None:
    """A clone whose remote keeps the user and password of its URL (as one an earlier release made).

    The pull fetches with them, and the clone's remote keeps the URL without
    them; later pulls still authenticate. The URL comes from the caller, or,
    when none is given, from the clone's own remote.
    """
    server = basic_auth_git_server
    url = server.url("myrepo", f"{server.user}:{server.password}")
    clone = Repo.clone_from(url, tmp_path / "earlier")
    git_dir = Path(clone.git_dir)
    assert helpers.files_holding(git_dir, server.password) == ["config"]
    tracker = BranchTracker(clone, retry_config=_NO_RETRY, repo_url=url if given else None)

    for name in ("2.txt", "3.txt"):
        helpers.create_new_file_commit(local_repo, Path(local_repo.working_dir) / name)
        has_changes, _, latest = tracker.pull()

        assert has_changes is True
        assert latest == local_repo.head.commit == clone.head.commit
        assert helpers.files_holding(git_dir, server.password) == []
        assert clone.remotes.origin.url == server.url("myrepo")


def test_a_clone_whose_config_cannot_be_written_loses_the_credential_later(
    basic_auth_git_server: BasicAuthGitServer, local_repo: Repo, tmp_path: Path, helpers: Helpers
) -> None:
    """A clone whose config git cannot write at the first pull (its lock is held).

    Its remote keeps the user and password of its URL. That pull still brings
    the new commit, with a WARNING that holds no password; the next pull, once
    the config can be written, takes the credential out.
    """
    server = basic_auth_git_server
    url = server.url("myrepo", f"{server.user}:{server.password}")
    clone = Repo.clone_from(url, tmp_path / "earlier")
    git_dir = Path(clone.git_dir)
    lock = git_dir / "config.lock"
    lock.touch()
    tracker = BranchTracker(clone, retry_config=_NO_RETRY)
    helpers.create_new_file_commit(local_repo, Path(local_repo.working_dir) / "2.txt")

    with capture_records() as captured:
        has_changes, _, latest = tracker.pull()

    assert has_changes is True
    assert latest == local_repo.head.commit
    warnings = [r["message"] for r in captured.emitted if r["level"].name == "WARNING"]
    assert len(warnings) == 1, warnings
    assert "credentials" in warnings[0], warnings
    assert not any(server.password in r["message"] for r in captured.emitted)
    assert helpers.files_holding(git_dir, server.password) == ["config"]

    lock.unlink()
    helpers.create_new_file_commit(local_repo, Path(local_repo.working_dir) / "3.txt")
    has_changes, _, latest = tracker.pull()

    assert has_changes is True
    assert latest == local_repo.head.commit
    assert helpers.files_holding(git_dir, server.password) == []


def test_a_pull_with_a_password_git_cannot_be_given_fails_without_git(
    local_repo_clone: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A password with a newline, which git's credential helpers cannot carry.

    The pull fails as any git failure, with an ERROR that says why, git is not
    run, and the pull leaves the clone's remote as it was.
    """
    url = "http://alice:a%0Ab@git.example.test/r.git"
    local_repo_clone.remotes.origin.set_url(url)
    tracker = BranchTracker(local_repo_clone, repo_url=url, retry_config=_NO_RETRY)
    remote_url = local_repo_clone.remotes.origin.url
    run: list[tuple[object, ...]] = []
    monkeypatch.setattr(CloneGit, "run", lambda *a, **_k: run.append(a))

    with capture_records() as captured, pytest.raises(GitFailedError):
        tracker.pull()

    errors = [r["message"] for r in captured.emitted if r["level"].name == "ERROR"]
    assert len(errors) == 1, errors
    assert "newline" in errors[0], errors
    assert run == []
    assert local_repo_clone.remotes.origin.url == remote_url


def test_a_fetch_record_that_cannot_be_written_is_logged_and_the_pull_stands(
    local_repo: Repo, local_repo_clone: Repo, helpers: Helpers, tmp_path: Path
) -> None:
    """A record git's directory cannot hold (here a link into a directory that is not there).

    One WARNING, and the pull brings the remote's commits all the same.
    """
    tracker = BranchTracker(repo=local_repo_clone, retry_config=_NO_RETRY)
    _record(local_repo_clone).symlink_to(tmp_path / "no-such-dir" / "record")
    helpers.create_new_file_commit(local_repo, Path(local_repo.working_dir) / "2.txt")

    with capture_records() as captured:
        has_changes, _, latest = tracker.pull()

    assert has_changes is True
    assert latest == local_repo.head.commit
    warnings = [r["message"] for r in captured.deployed if r["level"].name == "WARNING"]
    assert len(warnings) == 1, warnings
    assert "Could not record" in warnings[0], warnings
    assert last_fetch_time(local_repo_clone.git_dir) is None


def test_a_repack_that_fails_is_a_warning_and_is_not_run_again(
    local_repo_clone: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It would fail again after every update; the clone serves without it."""
    tracker = BranchTracker(local_repo_clone, retry_config=_NO_RETRY)
    commands: list[str] = []

    def _fails(_git: CloneGit, command: str, *_args: str, **_kwargs: object) -> None:
        commands.append(command)
        raise GitCommandError(["git", command], 128, "No space left on device")

    monkeypatch.setattr(CloneGit, "run", _fails)

    with capture_records() as captured:
        tracker.collect_garbage()
        tracker.collect_garbage()

    assert commands == ["gc"]
    warnings = [r["message"] for r in captured.deployed if r["level"].name == "WARNING"]
    assert len(warnings) == 1, warnings
    assert "No space left on device" in warnings[0], warnings


def test_the_clone_is_repacked_once_it_holds_many_packs(
    local_repo: Repo, local_repo_clone: Repo, helpers: Helpers
) -> None:
    """The pulls start no repack of their own: it would go on in the background after a stop."""
    with local_repo_clone.config_writer() as config:
        config.set_value("gc", "autoPackLimit", "1")
        config.set_value("fetch", "unpackLimit", "1")
    tracker = BranchTracker(local_repo_clone, retry_config=_NO_RETRY)
    for number in range(3):
        helpers.create_new_file_commit(local_repo, Path(local_repo.working_dir) / f"{number}.txt")
        tracker.pull()
    packs = Path(local_repo_clone.git_dir) / "objects" / "pack"
    packs_after_the_pulls = len(list(packs.glob("*.pack")))

    tracker.collect_garbage()

    assert packs_after_the_pulls == 3
    assert len(list(packs.glob("*.pack"))) < 3
    assert tracker.latest_commit == local_repo.head.commit
