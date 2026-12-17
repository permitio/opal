"""The SSH host key of the policy repository outside scopes mode, against a local sshd.

Outside scopes mode the policy repository is cloned by RepoCloner and fetched
by BranchTracker, git through GitPython.

The first clone records the host's key beside the key file; a later
fetch refuses a host whose key changed. A host the server user's own
known_hosts names must have one of its keys there, and is not recorded
again.
"""

from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from git import GitCommandError, Repo
from opal_common.config import opal_common_config
from opal_common.git_utils import env
from opal_common.git_utils.branch_tracker import BranchTracker
from opal_common.git_utils.exceptions import GitFailed
from opal_common.git_utils.repo_cloner import RepoCloner
from tenacity import stop_after_attempt

if TYPE_CHECKING:
    from collections.abc import Callable

    from opal_server.tests.conftest import GitOrigin, Sshd

_ONCE = {"stop": stop_after_attempt(1), "reraise": True}


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(opal_common_config, "GIT_SSH_KEY_FILE", str(tmp_path / "keys" / "repo_key"))
    monkeypatch.setattr(opal_common_config, "GIT_SSH_KNOWN_HOSTS", None)
    monkeypatch.setattr(env, "_SYSTEM_KNOWN_HOSTS", str(tmp_path / "none"))
    return home


def _record() -> Path:
    return Path(opal_common_config.GIT_SSH_KEY_FILE).parent / "opal_known_hosts"


def _name(sshd: Sshd) -> str:
    return f"[127.0.0.1]:{sshd.port}"


async def _clone(sshd: Sshd, origin: GitOrigin, dest: Path) -> Repo:
    cloner = RepoCloner(
        sshd.url(origin.path),
        str(dest),
        branch_name="master",
        retry_config=_ONCE,
        ssh_key=sshd.client_key,
    )
    return (await cloner.clone()).repo


@pytest.mark.asyncio
async def test_the_first_clone_records_the_host_key_and_a_changed_one_is_refused(
    home: Path, sshd: Sshd, make_origin: Callable[[Path], GitOrigin], tmp_path: Path
) -> None:
    origin = make_origin(tmp_path / "served" / "repo.git")

    repo = await _clone(sshd, origin, tmp_path / "clone")
    tracker = BranchTracker(repo, ssh_key=sshd.client_key, retry_config=_ONCE)
    origin.commit("master")
    has_changes, _, _ = tracker.pull()

    assert has_changes
    assert sshd.public_key("host_key") in _record().read_text()
    assert not (home / ".ssh" / "known_hosts").exists()

    recorded = _record().read_text()
    _record().write_text(f"{_name(sshd)} {sshd.public_key('other_host_key')}\n")
    origin.commit("master")
    with pytest.raises(GitCommandError):
        tracker.pull()
    with pytest.raises(GitFailed):
        await _clone(sshd, origin, tmp_path / "clone-again")

    # The record put back: the same fetch goes through, so it was the key.
    _record().write_text(recorded)
    has_changes, _, _ = tracker.pull()
    assert has_changes


@pytest.mark.parametrize("listed", ["its key", "another key"])
@pytest.mark.asyncio
async def test_a_host_the_user_s_known_hosts_names_must_match_it(
    listed: str, home: Path, sshd: Sshd, make_origin: Callable[[Path], GitOrigin], tmp_path: Path
) -> None:
    """~/.ssh/known_hosts (the image ships GitHub's keys there) is read, never written.

    A host it names with its key is taken and not recorded; with another key,
    refused.
    """
    origin = make_origin(tmp_path / "served" / "repo.git")
    known = home / ".ssh" / "known_hosts"
    known.parent.mkdir()
    key = "host_key" if listed == "its key" else "other_host_key"
    contents = f"{_name(sshd)} {sshd.public_key(key)}\n"
    known.write_text(contents)

    if listed == "its key":
        repo = await _clone(sshd, origin, tmp_path / "clone")
        assert (
            repo.head.commit.hexsha == origin.repo.references["refs/heads/master"].target.__str__()
        )
        assert not _record().exists() or _name(sshd) not in _record().read_text()
    else:
        with pytest.raises(GitFailed):
            await _clone(sshd, origin, tmp_path / "clone")
    assert known.read_text() == contents


@pytest.mark.parametrize("listed", [True, False], ids=["listed", "not-listed"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("home")
async def test_with_a_known_hosts_setting_only_its_hosts_are_taken(
    *,
    listed: bool,
    sshd: Sshd,
    make_origin: Callable[[Path], GitOrigin],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    origin = make_origin(tmp_path / "served" / "repo.git")
    path = tmp_path / "known_hosts"
    contents = f"{_name(sshd)} {sshd.public_key('host_key')}\n" if listed else ""
    path.write_text(contents)
    monkeypatch.setattr(opal_common_config, "GIT_SSH_KNOWN_HOSTS", str(path))

    if listed:
        await _clone(sshd, origin, tmp_path / "clone")
    else:
        with pytest.raises(GitFailed):
            await _clone(sshd, origin, tmp_path / "clone")
    assert path.read_text() == contents
    assert not _record().exists()
