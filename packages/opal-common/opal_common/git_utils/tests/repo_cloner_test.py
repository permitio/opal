import os
import sys

import pytest

# Add root opal dir to use local src as package for tests (i.e, no need for python -m pytest)
root_dir = os.path.abspath(
    os.path.join(
        os.path.dirname(__file__),
        os.path.pardir,
        os.path.pardir,
        os.path.pardir,
    )
)
sys.path.append(root_dir)

import math
import threading
import time
from pathlib import Path

from git import Repo
from opal_common.confi import Confi
from opal_common.git_utils.branch_tracker import BranchTracker, last_fetch_time
from opal_common.git_utils.exceptions import GitFailed
from opal_common.git_utils.repo_cloner import RepoCloner
from opal_common.git_utils.url_credentials import (
    git_credential_env,
    remote_url_for_git,
    url_credential,
)
from opal_common.tests.log_capture import capture_records
from tenacity import stop, wait

VALID_REPO_REMOTE_URL_HTTPS = "https://github.com/permitio/fastapi_websocket_pubsub.git"

VALID_REPO_REMOTE_URL_SSH = "git@github.com:permitio/fastapi_websocket_pubsub.git"

INVALID_REPO_REMOTE_URL = "git@github.com:permitio/no_such_repo.git"


@pytest.mark.asyncio
async def test_repo_cloner_clone_local_repo(local_repo: Repo):
    """Checks that the cloner can handle a local repo url."""
    repo: Repo = local_repo

    root: str = repo.working_tree_dir
    target_path: str = Path(root).parent / "target"

    result = await RepoCloner(repo_url=root, clone_path=target_path).clone()

    assert Path(result.repo.working_tree_dir) == target_path


@pytest.mark.asyncio
async def test_a_clone_dates_its_fetch_record(local_repo: Repo):
    """A clone is a fetch of every branch: GET /policy reads the record to
    tell how recently the clone saw the remote's branch."""
    target_path = Path(local_repo.working_tree_dir).parent / "target"
    before = math.floor(time.time())

    result = await RepoCloner(
        repo_url=local_repo.working_tree_dir, clone_path=str(target_path)
    ).clone()

    assert last_fetch_time(result.repo.git_dir) >= before


@pytest.mark.asyncio
async def test_repo_cloner_clone_remote_repo_https_url(tmp_path):
    """Cloner can handle a valid remote git url (https:// scheme)"""
    target_path: Path = tmp_path / "target"
    result = await RepoCloner(
        repo_url=VALID_REPO_REMOTE_URL_HTTPS, clone_path=target_path
    ).clone()
    assert Path(result.repo.working_tree_dir) == target_path


@pytest.mark.asyncio
async def test_repo_cloner_clone_remote_repo_ssh_url(tmp_path):
    """Cloner can handle a valid remote git url (ssh scheme)"""
    target_path: Path = tmp_path / "target"

    # fastapi_websocket_pubsub is a *public* repository, however
    # accessing with an ssh url always demands a valid ssh key.
    # when running in CI (github actions) the actions machine does
    # not have access to the ssh key of a valid user, causing the
    # clone to fail.
    # we could store a real secret in the repo secret, but it's probably
    # not smart/secure enough since the secret is decrypted on the actions runner
    # machine. thus we simply expect the clone to fail when running in ci.
    confi = Confi(is_model=False)
    running_in_ci = confi.bool("CI", False) or confi.bool("GITHUB_ACTIONS", False)

    if running_in_ci:
        with pytest.raises(GitFailed):
            # result =
            await RepoCloner(
                repo_url=VALID_REPO_REMOTE_URL_SSH,
                clone_path=target_path,
                clone_timeout=5,
            ).clone()
    else:
        result = await RepoCloner(
            repo_url=VALID_REPO_REMOTE_URL_SSH, clone_path=target_path
        ).clone()
        assert Path(result.repo.working_tree_dir) == target_path


@pytest.mark.asyncio
async def test_repo_cloner_clone_fail_on_invalid_remote_url(tmp_path):
    """If remote url is invalid, cloner will retry with tenacity until the last
    attempt is failed, and then throw GitFailed."""
    target_path: Path = tmp_path / "target"
    with pytest.raises(GitFailed):
        await RepoCloner(
            repo_url=INVALID_REPO_REMOTE_URL, clone_path=target_path, clone_timeout=5
        ).clone()


@pytest.fixture
def class_retry_config(monkeypatch) -> dict:
    """RepoCloner's class default, as a copy this test may see changed without
    changing it for the tests after it."""
    default = dict(RepoCloner.DEFAULT_RETRY_CONFIG)
    monkeypatch.setattr(RepoCloner, "DEFAULT_RETRY_CONFIG", default)
    return default


def _missing_url(tmp_path: Path) -> str:
    return str(tmp_path / "no-such-repo")


@pytest.mark.asyncio
async def test_a_clone_timeout_holds_only_its_own_cloner(
    local_repo: Repo, tmp_path, class_retry_config
):
    """A cloner made with a clone timeout gives up at it; a cloner made after
    it without one still retries past that time, until the repository shows up,
    and the class default is left as it was."""
    before = dict(class_retry_config)
    with pytest.raises(GitFailed):
        await RepoCloner(
            repo_url=_missing_url(tmp_path),
            clone_path=tmp_path / "timed",
            clone_timeout=1,
        ).clone()
    assert class_retry_config == before

    late = tmp_path / "late"
    untimed = RepoCloner(repo_url=str(late), clone_path=tmp_path / "untimed")
    move = threading.Timer(2.0, os.rename, (local_repo.working_tree_dir, late))
    move.start()
    try:
        result = await untimed.clone()
    finally:
        move.join()

    assert Path(result.repo.working_tree_dir) == tmp_path / "untimed"
    assert class_retry_config == before


@pytest.mark.asyncio
async def test_a_clone_timeout_does_not_change_the_retry_config_given(
    tmp_path, class_retry_config
):
    """The timeout applies to the cloner it was given to; the retry config
    passed in is not changed, so a cloner made with it later keeps its own
    stop."""
    stop_after_two = stop.stop_after_attempt(2)
    config = {"wait": wait.wait_none(), "stop": stop_after_two, "reraise": True}

    RepoCloner(
        repo_url=_missing_url(tmp_path),
        clone_path=tmp_path / "timed",
        retry_config=config,
        clone_timeout=30,
    )

    assert config == {"wait": config["wait"], "stop": stop_after_two, "reraise": True}
    started = time.monotonic()
    with pytest.raises(GitFailed):
        await RepoCloner(
            repo_url=_missing_url(tmp_path),
            clone_path=tmp_path / "untimed",
            retry_config=config,
        ).clone()
    assert time.monotonic() - started < 10


@pytest.mark.parametrize(
    "basic_auth_git_server", ["user-password", "user-alone"], indirect=True
)
@pytest.mark.asyncio
async def test_a_clone_keeps_no_credential_of_its_url(
    basic_auth_git_server, local_repo: Repo, tmp_path, helpers
):
    """A clone of an http URL with a user and password in it, or a user alone
    (sent with an empty password): the password, or the user, is in no file of
    the clone's .git (its config and reflogs included), and a later pull still
    authenticates and brings a new commit, on the clone opened again (as a
    restarted server does: the Repo clone_from returns keeps the clone's
    environment)."""
    server = basic_auth_git_server
    url = server.url("myrepo", server.userinfo)
    target = tmp_path / "target"

    result = await RepoCloner(url, str(target), clone_timeout=30).clone()

    git_dir = target / ".git"
    assert helpers.files_holding(git_dir, server.secret) == []
    assert result.repo.remotes.origin.url == server.url("myrepo")

    helpers.create_new_file_commit(
        local_repo, Path(local_repo.working_tree_dir) / "new.rego"
    )
    tracker = BranchTracker(Repo(target), repo_url=url)
    has_changes, _, latest = tracker.pull()

    assert has_changes
    assert latest == local_repo.head.commit
    assert helpers.files_holding(git_dir, server.secret) == []


@pytest.mark.parametrize(
    "url, for_git, credential",
    [
        (
            "https://alice:s%40cr3t@git.example.test/r.git",
            "https://git.example.test/r.git",
            ("https", "git.example.test", "alice", "s@cr3t"),
        ),
        (
            "http://tok3n@git.example.test:8080/r.git",
            "http://git.example.test:8080/r.git",
            ("http", "git.example.test:8080", "tok3n", ""),
        ),
        ("https://git.example.test/r.git", "https://git.example.test/r.git", None),
        (
            "ssh://git:s3cret@git.example.test/r.git",
            "ssh://git:s3cret@git.example.test/r.git",
            None,
        ),
        ("git@git.example.test:org/r.git", "git@git.example.test:org/r.git", None),
        ("/srv/policy.git", "/srv/policy.git", None),
        (
            "https://alice:s3cret@git.example.test:port/r.git",
            "https://alice:s3cret@git.example.test:port/r.git",
            None,
        ),
    ],
    ids=["user-password", "user-alone", "none", "ssh", "scp", "path", "no-parse"],
)
def test_the_url_git_is_given_and_the_credential_it_gets(url, for_git, credential):
    """git is given an http(s) URL without its user and password, percent-
    decoded for the credential helper (an empty password for a user alone);
    any other URL as it is, with no helper: an SSH one, a path, one that names
    neither, one that does not parse."""
    assert remote_url_for_git(url) == for_git
    assert url_credential(url) == credential
    assert bool(git_credential_env(url)) == (credential is not None)


@pytest.mark.asyncio
async def test_a_clone_keeps_the_git_config_the_environment_gives(
    basic_auth_git_server, tmp_path, monkeypatch, helpers
):
    """The credential helper is added after the git config entries the
    environment already gives (GIT_CONFIG_COUNT), which still apply."""
    server = basic_auth_git_server
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "http.extraHeader")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "X-Opal-Test: kept")
    url = server.url("myrepo", f"{server.user}:{server.password}")
    target = tmp_path / "target"

    await RepoCloner(url, str(target), clone_timeout=30).clone()

    assert server.requests
    assert {r.get("X-Opal-Test") for r in server.requests} == {"kept"}
    assert helpers.files_holding(target / ".git", server.password) == []


@pytest.mark.parametrize(
    "url, count, named",
    [
        ("http://alice:a%0Ab@git.example.test/r.git", None, "newline"),
        ("http://alice%00:s3cret@git.example.test/r.git", None, "NUL"),
        ("http://alice:s3cret@git.example.test/r.git", "one", "GIT_CONFIG_COUNT"),
    ],
    ids=["newline", "nul", "config-count"],
)
@pytest.mark.asyncio
async def test_a_credential_git_cannot_be_given_fails_the_clone_at_once(
    tmp_path, monkeypatch, url, count, named
):
    """A user or password with a newline or a NUL, or an environment whose
    GIT_CONFIG_COUNT is not a count: the clone fails with an ERROR that says
    why, without a try, and the credential is in no log line."""
    if count is not None:
        monkeypatch.setenv("GIT_CONFIG_COUNT", count)
    target = tmp_path / "target"

    with capture_records() as captured, pytest.raises(GitFailed):
        await RepoCloner(url, str(target), clone_timeout=5).clone()

    errors = [r["message"] for r in captured.emitted if r["level"].name == "ERROR"]
    assert len(errors) == 1 and named in errors[0], errors
    assert not any("s3cret" in r["message"] for r in captured.emitted)
    assert not (target / ".git").exists()


@pytest.mark.asyncio
async def test_a_clone_and_its_pulls_leave_the_helpers_of_git_config_alone(
    basic_auth_git_server, local_repo: Repo, tmp_path, monkeypatch, helpers
):
    """A credential helper git's config files name (a store in the global
    config, here holding a wrong password for the server): the clone and a
    later pull of a URL with a user and password authenticate with the URL's,
    without asking that helper, and give it nothing to store."""
    server = basic_auth_git_server
    store = tmp_path / "git-credentials"
    stored = f"http://{server.user}:wrong@127.0.0.1%3a{server.server_address[1]}\n"
    store.write_text(stored)
    global_config = tmp_path / "gitconfig"
    global_config.write_text(f"[credential]\n\thelper = store --file={store}\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    url = server.url("myrepo", f"{server.user}:{server.password}")
    target = tmp_path / "target"

    await RepoCloner(url, str(target), clone_timeout=30).clone()

    assert store.read_text() == stored
    helpers.create_new_file_commit(
        local_repo, Path(local_repo.working_tree_dir) / "new.rego"
    )
    has_changes, _, latest = BranchTracker(Repo(target), repo_url=url).pull()
    assert has_changes
    assert latest == local_repo.head.commit
    assert store.read_text() == stored
