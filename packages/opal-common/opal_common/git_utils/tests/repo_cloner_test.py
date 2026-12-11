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

import threading
import time
from pathlib import Path

from git import Repo
from opal_common.confi import Confi
from opal_common.git_utils.exceptions import GitFailed
from opal_common.git_utils.repo_cloner import RepoCloner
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
