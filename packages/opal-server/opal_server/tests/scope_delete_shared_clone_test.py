"""DELETE /scopes/{scope_id} and a clone other scopes still use.

A clone directory is removed only once no stored scope maps to it: the
scopes of one repository share a clone, which stays until the last of them
is deleted. Its lock file goes with it.
"""

import asyncio
import errno
import shutil
from typing import TYPE_CHECKING, Any, Never, cast

import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_server import git_cli
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher
from opal_server.scopes.purge import LeaderScopePurger, handle_purge_message
from opal_server.scopes.scope_repository import ScopeNotFoundError
from opal_server.scopes.service import ScopesService
from opal_server.tests.git_clone import fresh_fetcher_state

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi_websocket_pubsub import PubSubEndpoint
    from opal_server.scopes.scope_repository import ScopeRepository

_URL = "https://git.example.test/org/policies.git"


class _Store:
    def __init__(self, scopes: list[Scope]) -> None:
        self.stored: dict[str, Scope] = {s.scope_id: s for s in scopes}

    async def get(self, scope_id: str) -> Scope:
        if scope_id not in self.stored:
            raise ScopeNotFoundError(scope_id)
        return self.stored[scope_id]

    async def all(self) -> list[Scope]:
        return list(self.stored.values())

    async def delete(self, scope_id: str) -> None:
        self.stored.pop(scope_id, None)


class _PubSub:
    """Runs purge requests through the leader and their confirmations through every worker.

    As the broadcaster would.
    """

    def __init__(self) -> None:
        self.purger: LeaderScopePurger | None = None

    async def publish(self, _topics: list[str], data: dict[str, Any] | None = None) -> None:
        assert data is not None
        if data.get("confirmed"):
            await handle_purge_message(None, data)
            return
        assert self.purger is not None
        task = await self.purger.handle(None, data)
        if task is not None:
            await task


def _scope(scope_id: str, branch: str) -> Scope:
    return Scope(
        scope_id=scope_id,
        policy=GitPolicyScopeSource(source_type="git", url=_URL, branch=branch, auth=NoAuthData()),
        data={"entries": []},
    )


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fresh_fetcher_state(monkeypatch)
    monkeypatch.setattr(opal_server_config, "BASE_DIR", str(tmp_path))


async def _delete(service: ScopesService, scope_id: str) -> None:
    await service.delete_scope(scope_id)
    while service._local_purges:
        await asyncio.gather(*list(service._local_purges), return_exceptions=True)


def _setup(tmp_path: Path, branches: list[str]) -> tuple[ScopesService, list[Path]]:
    scopes = [_scope(f"dl-{x}", b) for x, b in zip("abc", branches, strict=False)]
    store = cast("ScopeRepository", _Store(scopes))
    pubsub = _PubSub()
    endpoint = cast("PubSubEndpoint", pubsub)
    pubsub.purger = LeaderScopePurger(base_dir=tmp_path, scopes=store, pubsub_endpoint=endpoint)
    service = ScopesService(base_dir=tmp_path, scopes=store, pubsub_endpoint=endpoint)
    clones = [GitPolicyFetcher.repo_clone_path(tmp_path, s.policy) for s in scopes]
    for clone in clones:
        (clone / ".git").mkdir(parents=True, exist_ok=True)
    return service, clones


@pytest.mark.asyncio
async def test_a_clone_stays_until_the_last_scope_that_uses_it_is_deleted(tmp_path: Path) -> None:
    service, clones = _setup(tmp_path, ["main", "dev", "prod"])
    assert len(set(clones)) == 1

    await _delete(service, "dl-a")
    assert clones[0].exists()
    await _delete(service, "dl-b")
    assert clones[0].exists()
    await _delete(service, "dl-c")
    assert not clones[0].exists()


@pytest.mark.parametrize("cloned", [True, False], ids=["cloned", "never_cloned"])
@pytest.mark.asyncio
async def test_deleting_a_scope_clone_leaves_no_lock_file(tmp_path: Path, *, cloned: bool) -> None:
    """The delete removes the clone's lock file too.

    It also removes the lock file that taking the clone's lock made for a
    scope never cloned.

    Mutation: leaving the lock file in place keeps '.<id>.lock' beside the
    clones of every deleted scope.
    """
    service, clones = _setup(tmp_path, ["main"])
    if not cloned:
        shutil.rmtree(clones[0])
    lock = git_cli.clone_lock_path(clones[0])

    await _delete(service, "dl-a")

    assert not clones[0].exists()
    assert not lock.exists()
    assert clones[0].parent.is_dir()


@pytest.mark.asyncio
async def test_a_delete_removes_what_a_dead_op_recorded_in_the_lock_left(tmp_path: Path) -> None:
    """A dead op's lock record goes once what that op left beside the clone is gone.

    A lock file recording an op whose process died goes once what that op
    left beside the clone is gone (git_cli.remove_dead_op_leftovers).

    Mutation: unlinking the lock file without removing what the dead op left
    strands that directory with no record of it.
    """
    service, clones = _setup(tmp_path, ["main"])
    lock = git_cli.clone_lock_path(clones[0])
    lock.write_text("4194303\n")  # an op whose process died
    left = clones[0].parent / f".{clones[0].name}.clone-dead1"
    (left / ".git").mkdir(parents=True)

    await _delete(service, "dl-a")

    assert not clones[0].exists()
    assert not left.exists()
    assert not lock.exists()


@pytest.mark.asyncio
async def test_a_lock_file_kept_while_a_dead_op_s_leftovers_stay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dead op's record stays while what it left cannot all be removed.

    The record of an op whose process died stays while what it left cannot
    all be removed: the next op on the clone, or the pre-fork sweep, tries
    again.

    Mutation: unlinking the lock file whatever the removal of the leftovers
    says loses the record.
    """
    service, clones = _setup(tmp_path, ["main"])
    lock = git_cli.clone_lock_path(clones[0])
    lock.write_text("4194303\n")
    monkeypatch.setattr(git_cli, "remove_dead_op_leftovers", lambda _path: False)

    await _delete(service, "dl-a")

    assert not clones[0].exists()
    assert lock.read_text() == "4194303\n"


@pytest.mark.asyncio
async def test_a_delete_that_fails_keeps_the_lock_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clone and its lock stay where the clone's removal fails.

    The clone stays where its removal fails (a directory this server cannot
    write), and so does the lock every git op on it takes.

    Mutation: removing the lock file whether the clone went or not removes
    that of a clone still there.
    """
    service, clones = _setup(tmp_path, ["main"])
    lock = git_cli.clone_lock_path(clones[0])

    def refused(path: str | Path, *_args: object, **_kwargs: object) -> Never:
        raise PermissionError(errno.EACCES, "Permission denied", str(path))

    monkeypatch.setattr(shutil, "rmtree", refused)

    await _delete(service, "dl-a")

    assert clones[0].is_dir()
    assert lock.exists()


@pytest.mark.asyncio
async def test_a_clone_made_again_after_a_delete_still_takes_its_lock(tmp_path: Path) -> None:
    """take_clone_lock opens a new lock file once the delete removed the old one.

    It locks as before.
    """
    service, clones = _setup(tmp_path, ["main"])
    await _delete(service, "dl-a")

    fd = git_cli.take_clone_lock(clones[0])
    assert fd is not None
    try:
        assert git_cli.take_clone_lock(clones[0]) is None
        assert git_cli.clone_lock_path(clones[0]).exists()
    finally:
        git_cli.drop_clone_lock(fd)
