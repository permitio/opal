"""A scope fetch asks the remote only for the branches its syncs need.

A refresh, a PUT or a missing branch asks for its scope's branch; the syncs
that wait for the clone while its fetch runs share the next fetch, which asks
for all their branches; a sync pass asks for every branch its scopes track on
the clone, or for the whole refspec above
SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES (0: every fetch). Each branch is one
one-wildcard refspec, so over protocol v2 one ``ref-prefix`` line, and the
server lists only the branches that match. Each fetch records, per branch,
when it started, in the clone's .git/opal-fetched.

Real git against a local ``git http-backend`` (conftest's git_http), whose
request bodies hold the ``ref-prefix`` lines git sent.
"""

import asyncio
import datetime as dt
import hashlib
import shutil
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pygit2
import pytest
from fastapi_websocket_pubsub import PubSubEndpoint
from opal_common.logger import logger
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.schemas.scopes import Scope
from opal_server import git_cli, git_fetcher
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.git_cli import (
    CloneTooLargeError,
    GitCliBusyError,
    GitCliLocalError,
    GitCliTimeoutError,
    cli_fetch,
    validate_git_cli_settings,
)
from opal_server.git_fetcher import (
    GitConcurrencyLimitExceededError,
    GitPolicyFetcher,
    _mark_git_op_done,
    _mark_git_op_started,
)
from opal_server.scopes.purge import purge_local_memory
from opal_server.scopes.scope_repository import ScopeRepository
from opal_server.scopes.service import ScopesService
from opal_server.tests.conftest import GitHttpServer, GitOrigin
from opal_server.tests.scope_fakes import NullPubSub as _PubSub
from opal_server.tests.scope_fakes import ScopeStore as _Scopes

if TYPE_CHECKING:
    from loguru import Record


pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_WAIT = 30.0
_MISSING = "Did not find target branch on remote: "


class _Fetches:
    """The git command-line fetches the fetcher starts, with their keyword arguments.

    They run through the real cli_fetch. ``hold_at``: the index of a fetch
    that waits for ``release`` before git starts (``entered`` is set then).
    ``refuse``: the indexes of the fetches the server refuses (git_http's
    ``error`` while they run), from ``refuse_from`` on all of them.
    ``raise_at``: index -> what that fetch raises instead of running git, as
    git_cli's own errors do, after its on_gone.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.started: list[float] = []
        self.hold_at: int | None = None
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.refuse: set[int] = set()
        self.refuse_from: int | None = None
        self.raise_at: dict[int, BaseException] = {}


@pytest.fixture
def fetches(monkeypatch: pytest.MonkeyPatch, git_http: GitHttpServer) -> _Fetches:
    recorded = _Fetches()
    real = git_fetcher.cli_fetch

    async def fetch(
        repo_path: Path, remote: str, source: GitPolicyScopeSource, **kwargs: Any
    ) -> None:
        index = len(recorded.calls)
        recorded.calls.append(kwargs)
        recorded.started.append(time.monotonic())
        if index == recorded.hold_at:
            recorded.entered.set()
            try:
                await recorded.release.wait()
            except asyncio.CancelledError:
                kwargs["on_gone"](False)  # noqa: FBT003  # OnGone takes its flag positionally
                raise
        if index in recorded.raise_at:
            kwargs["on_gone"](False)  # noqa: FBT003  # OnGone takes its flag positionally
            raise recorded.raise_at[index]
        if index in recorded.refuse or (
            recorded.refuse_from is not None and index >= recorded.refuse_from
        ):
            git_http.error = "refused for the test"
        try:
            return await real(repo_path, remote, source, **kwargs)
        finally:
            git_http.error = None

    monkeypatch.setattr(git_fetcher, "cli_fetch", fetch)
    return recorded


@pytest.fixture(autouse=True)
def _state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_REPACK_PACK_LIMIT", 0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_KILL_GRACE", 0.5)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 60.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_SSH_KNOWN_HOSTS", None)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_PRUNE", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES", 1000)
    monkeypatch.setattr(git_fetcher, "_repacks_due", {})
    monkeypatch.setattr(git_fetcher, "_sync_passes_in_flight", 0)
    monkeypatch.setattr(git_fetcher, "_fetch_marks_warned", set())
    monkeypatch.setattr(git_fetcher, "_unfetchable_branches_warned", set())
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()
    yield
    GitPolicyFetcher.reset_caches()
    GitPolicyFetcher.source_backoff.clear()


@pytest.fixture
def origin(git_http: GitHttpServer, make_origin: Callable[[Path], GitOrigin]) -> GitOrigin:
    """The served origin: master, dev and feature/x."""
    return make_origin(git_http.root / "repo.git")


@pytest.fixture
def url(git_http: GitHttpServer, origin: GitOrigin) -> str:
    del origin  # asked for so that the served origin exists
    return git_http.url("repo.git")


def _source(url: str, branch: str) -> GitPolicyScopeSource:
    return GitPolicyScopeSource(source_type="git", url=url, branch=branch, auth=NoAuthData())


def _scope(scope_id: str, url: str, branch: str) -> Scope:
    return Scope(scope_id=scope_id, policy=_source(url, branch))


def _scope_on(url: str, branch: str) -> Scope:
    return _scope(f"s-{branch.replace('/', '-')}", url, branch)


def _service(tmp_path: Path, scopes: list[Scope]) -> ScopesService:
    return ScopesService(
        base_dir=tmp_path / "base",
        scopes=cast(ScopeRepository, _Scopes(scopes)),
        pubsub_endpoint=cast(PubSubEndpoint, _PubSub()),
    )


def _now() -> dt.datetime:
    """The time in UTC, as the server stamps the fetches a ``req_time`` is compared with."""
    return dt.datetime.now(dt.UTC)


async def _refresh(service: ScopesService, scope_id: str) -> None:
    """What POST /scopes/{id}/refresh has the leader do (the watcher's trigger)."""
    await service.sync_scope(scope_id=scope_id, force_fetch=True, req_time=_now())


async def _missing_branch_sync(service: ScopesService, scope_id: str) -> None:
    """The sync a policy bundle request asks for when the scope's branch is not in its clone."""
    await service.sync_scope(scope_id=scope_id, req_time=_now(), honor_backoff=True)


def _clone_path(tmp_path: Path, url: str) -> Path:
    return GitPolicyFetcher.repo_clone_path(tmp_path / "base", _source(url, "master"))


def _source_id(url: str) -> str:
    return GitPolicyFetcher.source_id(_source(url, "master"))


def _pkt_lines(body: bytes) -> list[bytes]:
    """The data of each pkt-line of ``body`` (flush and delimiter packets left out)."""
    lines: list[bytes] = []
    at = 0
    while at + 4 <= len(body):
        length = int(body[at : at + 4], 16)
        if length < 4:
            at += 4
            continue
        lines.append(body[at + 4 : at + length].rstrip(b"\n"))
        at += length
    return lines


def _listings(server: GitHttpServer) -> list[list[str]]:
    """The ref prefixes of each ls-refs request the server got, in order.

    One per fetch over protocol v2.
    """
    listings: list[list[str]] = []
    for body in server.bodies:
        lines = _pkt_lines(body)
        if b"command=ls-refs" not in lines:
            continue
        listings.append(
            [
                line[len(b"ref-prefix ") :].decode()
                for line in lines
                if line.startswith(b"ref-prefix ")
            ]
        )
    return listings


def _heads(branches: Iterable[str]) -> list[str]:
    return [f"refs/heads/{b}" for b in sorted(branches)]


def _remote_heads(clone: Path) -> dict[str, str]:
    repo = pygit2.Repository(str(clone))
    try:
        prefix = "refs/remotes/origin/"
        return {
            name[len(prefix) :]: str(repo.references[name].target)
            for name in repo.references
            if name.startswith(prefix) and not name.endswith("/HEAD")
        }
    finally:
        repo.free()


def _pending(url: str) -> set[str]:
    """The branches in the clone's batch."""
    return set(GitPolicyFetcher.pending_branches.get(_source_id(url), {}))


def _mark(clone: Path, name: str) -> Path:
    return clone / ".git" / "opal-fetched" / name


def _branch_mark(clone: Path, branch: str) -> Path:
    return _mark(clone, hashlib.sha256(branch.encode()).hexdigest()[:32])


def _failed_mark(clone: Path, branch: str) -> Path:
    return _mark(clone, hashlib.sha256(branch.encode()).hexdigest()[:32] + ".failed")


async def _until(condition: Callable[[], bool]) -> None:
    deadline = asyncio.get_running_loop().time() + _WAIT
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, "timed out"
        await asyncio.sleep(0.01)


@pytest.fixture
def records() -> Iterator[list[Record]]:
    seen: list[Record] = []
    sink = logger.add(lambda m: seen.append(m.record), level="DEBUG")
    yield seen
    logger.remove(sink)


async def _cloned(
    tmp_path: Path, url: str, git_http: GitHttpServer, branches: tuple[str, ...] = ("master",)
) -> ScopesService:
    """A service for scopes on ``branches`` whose clone exists.

    The server's log of request bodies starts empty after it.
    """
    service = _service(tmp_path, [_scope_on(url, b) for b in branches])
    await service.sync_scope(scope_id=_scope_on(url, branches[0]).scope_id)
    assert _clone_path(tmp_path, url).is_dir()
    git_http.bodies.clear()
    return service


def _push(origin: GitOrigin, *branches: str) -> dict[str, str]:
    """A new commit on each branch (made when missing); its new head."""
    heads: dict[str, str] = {}
    for branch in branches:
        if f"refs/heads/{branch}" not in origin.repo.references:
            origin.branch(branch)
        heads[branch] = origin.commit(branch)
    return heads


# --- what one sync asks for -----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("fetches")
async def test_a_refresh_asks_only_for_its_scopes_branch(
    tmp_path: Path, url: str, origin: GitOrigin, git_http: GitHttpServer
) -> None:
    service = await _cloned(tmp_path, url, git_http, ("master", "b1"))
    before = _remote_heads(_clone_path(tmp_path, url))
    pushed = _push(origin, "b1", "b2", "dev")

    await _refresh(service, "s-b1")

    assert _listings(git_http) == [["refs/heads/b1"]]
    assert _remote_heads(_clone_path(tmp_path, url)) == {**before, "b1": pushed["b1"]}


@pytest.mark.asyncio
@pytest.mark.usefixtures("fetches")
async def test_a_missing_branch_is_fetched_alone(
    tmp_path: Path, url: str, origin: GitOrigin, git_http: GitHttpServer
) -> None:
    service = await _cloned(tmp_path, url, git_http, ("master", "nb"))
    pushed = _push(origin, "nb", "dev")

    await _missing_branch_sync(service, "s-nb")

    assert _listings(git_http) == [["refs/heads/nb"]]
    heads = _remote_heads(_clone_path(tmp_path, url))
    assert heads["nb"] == pushed["nb"]
    assert heads["dev"] != pushed["dev"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("origin", "fetches")
async def test_a_burst_of_syncs_for_a_branch_the_remote_lacks_costs_one_fetch(
    tmp_path: Path, url: str, git_http: GitHttpServer
) -> None:
    """A fetch that asked for the branch and started after a request stands in for its own.

    It stands in for that request's own fetch.
    """
    service = await _cloned(tmp_path, url, git_http, ("master", "nope"))
    asked = _now()
    await _missing_branch_sync(service, "s-nope")

    await service.sync_scope(scope_id="s-nope", req_time=asked, honor_backoff=True)

    assert _listings(git_http) == [["refs/heads/nope"]]


@pytest.mark.asyncio
@pytest.mark.usefixtures("fetches")
async def test_a_recent_fetch_of_another_branch_does_not_stand_in(
    tmp_path: Path, url: str, origin: GitOrigin, git_http: GitHttpServer
) -> None:
    """A recent fetch of another branch does not stand in for a refresh.

    b1's fetch started after b2's refresh was asked for, but did not ask for
    b2: b2's refresh still fetches.
    """
    service = await _cloned(tmp_path, url, git_http, ("master", "b1", "b2"))
    pushed = _push(origin, "b1", "b2")
    asked = _now()
    await _refresh(service, "s-b1")

    await service.sync_scope(scope_id="s-b2", force_fetch=True, req_time=asked)

    assert _listings(git_http) == [["refs/heads/b1"], ["refs/heads/b2"]]
    assert _remote_heads(_clone_path(tmp_path, url))["b2"] == pushed["b2"]


@pytest.mark.asyncio
async def test_a_branch_gone_from_the_remote_does_not_fail_the_fetch(
    *,
    tmp_path: Path,
    url: str,
    origin: GitOrigin,
    git_http: GitHttpServer,
    fetches: _Fetches,
    records: list[Record],
) -> None:
    """A branch gone from the remote does not fail the fetch.

    An exact refspec for a branch the remote lacks would fail the whole
    fetch, and with it every scope that shares the fetch; a pattern matches
    nothing.
    """
    service = await _cloned(tmp_path, url, git_http, ("master", "dev", "gone"))
    fetches.hold_at = 0
    pushed = _push(origin, "dev")
    first = asyncio.create_task(_refresh(service, "s-master"))
    await asyncio.wait_for(fetches.entered.wait(), _WAIT)
    rest = [asyncio.create_task(_refresh(service, s)) for s in ("s-dev", "s-gone")]
    await _until(lambda: _pending(url) == {"dev", "gone"})

    fetches.release.set()
    await asyncio.wait_for(asyncio.gather(first, *rest), _WAIT)

    assert _listings(git_http) == [["refs/heads/master"], _heads({"dev", "gone"})]
    assert _remote_heads(_clone_path(tmp_path, url))["dev"] == pushed["dev"]
    assert _source_id(url) not in GitPolicyFetcher.source_backoff
    missing = [r["message"] for r in records if r["message"].startswith(_MISSING)]
    assert len(missing) == 1
    assert missing[0].startswith(_MISSING + "gone ")


@pytest.mark.asyncio
@pytest.mark.usefixtures("origin", "git_http")
async def test_a_branch_that_cannot_be_a_ref_is_not_asked_for(
    tmp_path: Path, url: str, fetches: _Fetches, records: list[Record]
) -> None:
    """No narrow fetch for it: the sync goes on to the change check on what the clone holds."""
    service = _service(tmp_path, [_scope("s-master", url, "master"), _scope("s-tilde", url, "x~1")])
    await service.sync_scope(scope_id="s-master")

    await _refresh(service, "s-tilde")

    assert fetches.calls == []
    assert [r for r in records if r["message"].startswith(_MISSING + "x~1 ")]


def test_names_that_cannot_be_branches_are_left_out_of_a_pass_s_fetch(tmp_path: Path) -> None:
    url = "https://git.example/repo.git"
    fetcher = GitPolicyFetcher(tmp_path, "s", _source(url, "own"))
    tracked = {_source_id(url): {"ok", "x~1", "has space", "a..b", ""}}

    with GitPolicyFetcher.sync_pass(tracked):
        assert fetcher._requested_branches() == frozenset({"ok", "own"})


def test_a_pass_with_no_name_that_can_be_a_branch_takes_the_whole_refspec(tmp_path: Path) -> None:
    url = "https://git.example/repo.git"
    fetcher = GitPolicyFetcher(tmp_path, "s", _source(url, "x~1"))

    with GitPolicyFetcher.sync_pass({_source_id(url): {"x~1"}}):
        assert fetcher._requested_branches() is None
    assert fetcher._requested_branches() == frozenset()


def test_the_cap_is_the_most_branches_a_fetch_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://git.example/repo.git"
    fetcher = GitPolicyFetcher(tmp_path, "s", _source(url, "own"))
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES", 2)

    with GitPolicyFetcher.sync_pass({_source_id(url): {"a"}}):
        assert fetcher._requested_branches() == frozenset({"a", "own"})
    with GitPolicyFetcher.sync_pass({_source_id(url): {"a", "b"}}):
        assert fetcher._requested_branches() is None


def test_a_cap_of_1_names_a_lone_branch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = "https://git.example/repo.git"
    fetcher = GitPolicyFetcher(tmp_path, "s", _source(url, "own"))
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES", 1)

    assert fetcher._requested_branches() == frozenset({"own"})
    with GitPolicyFetcher.sync_pass({_source_id(url): {"a"}}):
        assert fetcher._requested_branches() is None


@pytest.mark.parametrize(("length", "can"), [(1003, True), (1004, False)])
def test_a_branch_whose_tracking_ref_is_1024_bytes_cannot_be_asked_for(
    *, length: int, can: bool, tmp_path: Path
) -> None:
    """A branch whose tracking ref would be 1,024 bytes long cannot be asked for.

    ``refs/remotes/origin/`` is 20 bytes: libgit2 looks up a ref of 1,023
    bytes, and refuses one of 1,024 (ValueError).
    """
    url = "https://git.example/repo.git"
    fetcher = GitPolicyFetcher(tmp_path, "s", _source(url, "b" * length))

    assert fetcher.branch_can_be_a_ref() is can
    assert fetcher._requested_branches() == (frozenset({"b" * length}) if can else frozenset())


@pytest.mark.asyncio
@pytest.mark.usefixtures("git_http")
async def test_a_stored_branch_too_long_to_look_up_does_not_stop_its_clone(
    tmp_path: Path, url: str, origin: GitOrigin, fetches: _Fetches
) -> None:
    """A stored branch too long to look up does not stop its clone's fetches.

    A scope stored with such a branch before PUT refused it: its refresh
    fetches nothing and reports the branch missing, and the next refresh of
    another scope on the clone fetches as before.
    """
    long_name = "x" * 1004
    service = _service(
        tmp_path, [_scope("s-master", url, "master"), _scope("s-long", url, long_name)]
    )
    await service.sync_scope(scope_id="s-master")
    pushed = _push(origin, "master")

    await _refresh(service, "s-long")
    await _refresh(service, "s-master")
    await service.sync_scopes(run_due_repacks=False, honor_backoff=False)

    assert _remote_heads(_clone_path(tmp_path, url))["master"] == pushed["master"]
    assert all(long_name not in str(c["refspecs"]) for c in fetches.calls)
    assert _source_id(url) not in GitPolicyFetcher.source_backoff


def test_a_branch_whose_ref_cannot_be_looked_up_is_left_out_with_one_warning(
    tmp_path: Path, records: list[Record]
) -> None:
    url = "https://user:secret@git.example/repo.git"
    fetcher = GitPolicyFetcher(tmp_path, "s", _source(url, "ok"))

    class _References:
        def get(self, name: str) -> None:
            if name.endswith("/bad"):
                msg = "reference name too long"
                raise ValueError(msg)

    class _Repo:
        references = _References()

    for _ in range(2):
        args = fetcher._narrow_fetch_args(
            cast(pygit2.Repository, _Repo()), frozenset({"ok", "bad"})
        )

    assert args == {
        "refspecs": ["+refs/heads/ok*:refs/remotes/origin/ok*"],
        "negotiation_tips": [],
    }
    (warned,) = [r for r in records if r["level"].name == "WARNING"]
    assert _source_id(url) in warned["message"]
    assert "git.example" not in warned["message"]
    assert "secret" not in warned["message"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("origin")
async def test_a_fetch_with_no_branch_left_to_ask_for_is_a_local_failure(
    *,
    tmp_path: Path,
    url: str,
    git_http: GitHttpServer,
    fetches: _Fetches,
    monkeypatch: pytest.MonkeyPatch,
    records: list[Record],
) -> None:
    """A fetch with no branch left to ask for is not run, and counts as a local failure.

    Every requested branch's ref failed to look up: the fetch is not run (it
    would fetch no ref), and the sync counts a failure on this server, with
    git's status for a fatal error.
    """
    service = await _cloned(tmp_path, url, git_http, ("master", "b1"))
    monkeypatch.setattr(
        GitPolicyFetcher,
        "_narrow_fetch_args",
        lambda _self, _repo, _branches: {"refspecs": [], "negotiation_tips": []},
    )

    await _refresh(service, "s-b1")

    assert fetches.calls == []
    assert _source_id(url) not in GitPolicyFetcher.source_backoff
    (logged,) = [r["message"] for r in records if "a problem on this server" in r["message"]]
    assert (
        "git exited with status 128: fatal: no branch this fetch asks for can be "
        "looked up" in logged
    )


# --- the batch ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_refreshes_during_a_fetch_share_the_next_fetch(
    tmp_path: Path, url: str, origin: GitOrigin, git_http: GitHttpServer, fetches: _Fetches
) -> None:
    branches = ("b1", "b2", "b3", "b4")
    service = await _cloned(tmp_path, url, git_http, ("master", *branches))
    pushed = _push(origin, *branches)
    fetches.hold_at = 0
    first = asyncio.create_task(_refresh(service, "s-b1"))
    await asyncio.wait_for(fetches.entered.wait(), _WAIT)
    rest = [asyncio.create_task(_refresh(service, f"s-{b}")) for b in branches[1:]]
    await _until(lambda: _pending(url) == set(branches[1:]))

    fetches.release.set()
    await asyncio.wait_for(asyncio.gather(first, *rest), _WAIT)

    assert _listings(git_http) == [["refs/heads/b1"], _heads(branches[1:])]
    heads = _remote_heads(_clone_path(tmp_path, url))
    assert {b: heads[b] for b in branches} == pushed
    assert not GitPolicyFetcher.pending_branches.get(_source_id(url), {})


# The failures of the fetch a batch rides: whether it reached the remote, and
# how the test makes it.
_REACHED = {"refused": True, "timeout": True}
_NOT_REACHED = {
    "busy": GitCliBusyError(128, "fatal: another op holds the clone's lock"),
    "local": GitCliLocalError(128, "fatal: no space left on device"),
    "zombie-cap": GitConcurrencyLimitExceededError("too many git ops still running"),
    "cancelled": asyncio.CancelledError(),
}


def _scope_heads(clone: Path) -> dict[str, str]:
    """Scope id -> the head its last change check told its clients."""
    repo = pygit2.Repository(str(clone))
    try:
        prefix = "refs/heads/scopes/"
        return {
            name[len(prefix) :]: str(repo.references[name].target)
            for name in repo.references
            if name.startswith(prefix)
        }
    finally:
        repo.free()


async def _behind_a_held_fetch(
    service: ScopesService, url: str, fetches: _Fetches, waiting: tuple[str, ...]
) -> list[BaseException | None]:
    """Refresh s-master with its fetch held, then the scopes on ``waiting``; return their ends.

    The scopes on ``waiting`` join the clone's batch and wait; release the
    held fetch, and wait for every refresh to end. What each refresh returned
    or raised, s-master's first.
    """
    fetches.hold_at = 0
    first = asyncio.create_task(_refresh(service, "s-master"))
    await asyncio.wait_for(fetches.entered.wait(), _WAIT)
    rest = [asyncio.create_task(_refresh(service, f"s-{b}")) for b in waiting]
    await _until(lambda: _pending(url) == set(waiting))
    fetches.release.set()
    return await asyncio.wait_for(asyncio.gather(first, *rest, return_exceptions=True), _WAIT)


@pytest.mark.parametrize("cap", [1000, 0], ids=["narrow", "cap-0"])
@pytest.mark.parametrize("failure", [*_REACHED, *_NOT_REACHED])
@pytest.mark.asyncio
async def test_no_refresh_is_lost_when_the_fetch_it_rides_fails(
    *,
    failure: str,
    cap: int,
    tmp_path: Path,
    url: str,
    origin: GitOrigin,
    git_http: GitHttpServer,
    fetches: _Fetches,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No refresh is lost when the fetch it rides fails.

    The second fetch carries four refreshes' branches and fails: it counts
    only for its own sync (s-b1). One that reached the remote makes each of the
    others fetch once more when the source's backoff allows, all in one fetch;
    one that never reached it stands in for none of them, and each fetches for
    itself. Either way each of the other scopes sees its commit.

    Mutation: counting the failed fetch for every sync it carried (the
    spec's "a failed attempt counts") leaves s-b2..s-b4 on their old heads.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES", cap)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", 0.2)
    branches = ("b1", "b2", "b3", "b4")
    service = await _cloned(tmp_path, url, git_http, ("master", *branches))
    pushed = _push(origin, *branches)
    if failure == "refused":
        fetches.refuse = {1}
    elif failure == "timeout":
        fetches.raise_at[1] = GitCliTimeoutError("git fetch exceeded its timeout")
    else:
        fetches.raise_at[1] = _NOT_REACHED[failure]

    await _behind_a_held_fetch(service, url, fetches, branches)

    heads = _scope_heads(_clone_path(tmp_path, url))
    assert {b: heads.get(f"s-{b}") for b in branches[1:]} == {b: pushed[b] for b in branches[1:]}
    if failure in _REACHED:
        assert len(fetches.calls) == 3  # held, failed, the one retry
    assert not _pending(url)


@pytest.mark.asyncio
@pytest.mark.usefixtures("origin")
async def test_a_sync_whose_stand_in_failed_fetches_again_when_the_backoff_allows(
    tmp_path: Path,
    url: str,
    git_http: GitHttpServer,
    fetches: _Fetches,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not at once: the backoff the failure set governs when."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", 0.6)
    service = await _cloned(tmp_path, url, git_http, ("master", "b1", "b2"))
    fetches.refuse = {1}

    await _behind_a_held_fetch(service, url, fetches, ("b1", "b2"))

    assert len(fetches.calls) == 3
    assert fetches.started[2] - fetches.started[1] >= 0.5


@pytest.mark.asyncio
async def test_refreshes_a_fetch_stopped_at_the_size_limit_carried_fetch_once_more(
    *,
    tmp_path: Path,
    url: str,
    origin: GitOrigin,
    git_http: GitHttpServer,
    fetches: _Fetches,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refreshes a fetch stopped at the size limit carried fetch once more, together.

    A fetch git_cli stops at SCOPES_GIT_MAX_CLONE_BYTES (CloneTooLargeError)
    reached the remote and failed there: the refreshes whose branches it
    carried fetch once more, in one fetch, when the source's backoff allows,
    rather than each at once, each downloading up to the limit again.
    """
    backoff = 0.4
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", backoff)
    waiting = ("b1", "b2", "b3")
    for branch in waiting:
        origin.branch(branch)
    service = await _cloned(tmp_path, url, git_http, ("master", *waiting))
    fetches.raise_at[1] = CloneTooLargeError(
        "git downloaded past SCOPES_GIT_MAX_CLONE_BYTES, and was stopped"
    )

    outcomes = await _behind_a_held_fetch(service, url, fetches, waiting)

    assert not [o for o in outcomes if isinstance(o, BaseException)]
    assert len(fetches.started) == 3, "each refresh the stopped fetch carried fetched again"
    assert fetches.started[2] - fetches.started[1] >= backoff / 2


@pytest.mark.asyncio
async def test_a_refresh_that_waited_for_a_git_op_retries_its_failed_stand_in(
    *,
    tmp_path: Path,
    url: str,
    origin: GitOrigin,
    git_http: GitHttpServer,
    fetches: _Fetches,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two refreshes come in while a git op runs on the clone: both skip and wait for it.

    Once it ends, the first to take the clone's lock fetches both branches, and the remote refuses
    that fetch. The other refresh does not fetch for itself (a fetch that started after its request
    asked for its branch), so without a retry its scope would stay on its old head until its next
    refresh.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", 0.2)
    monkeypatch.setattr(git_fetcher, "_op_gone_waiters", {})
    monkeypatch.setattr(git_fetcher, "_git_op_bounds", {})
    branches = ("b1", "b2")
    for branch in branches:
        origin.branch(branch)
    service = await _cloned(tmp_path, url, git_http, ("master", *branches))
    pushed = _push(origin, *branches)
    fetches.refuse = {0}
    source_id = _source_id(url)
    _mark_git_op_started(source_id)
    try:
        refreshes = [asyncio.create_task(_refresh(service, f"s-{b}")) for b in branches]
        await _until(lambda: len(git_fetcher._op_gone_waiters.get(source_id, [])) == 2)
    finally:
        _mark_git_op_done(source_id)
    await asyncio.wait_for(asyncio.gather(*refreshes), _WAIT)

    heads = _scope_heads(_clone_path(tmp_path, url))
    assert len(fetches.calls) == 2, "the refresh whose stand-in failed did not fetch again"
    assert [b for b in branches if heads.get(f"s-{b}") == pushed[b]], (
        "neither scope got its new commit"
    )


@pytest.mark.parametrize("force_fetch", [True, False], ids=["forced", "hint-only"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("git_http")
async def test_a_down_remote_costs_two_fetches_for_twenty_refreshes_that_name_a_commit(
    *,
    force_fetch: bool,
    tmp_path: Path,
    url: str,
    origin: GitOrigin,
    fetches: _Fetches,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One of them fetches and fails, and one more fetch is for all of the others.

    Mutation: a named commit that only a fetch that worked settles has each of the refreshes
    fetch for itself, one after the other, each for as long as the remote takes to fail.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", 0.2)
    ids = [f"w{i}" for i in range(20)]
    scopes = [_scope_on(url, "master").model_copy(update={"scope_id": i}) for i in ids]
    service = _service(tmp_path, scopes)
    await service.sync_scope(scope_id=ids[0])
    pushed = _push(origin, "master")["master"]
    fetches.refuse_from = fetches.hold_at = 0
    asked = _now()

    def refresh(scope_id: str) -> asyncio.Task[str | None]:
        return asyncio.create_task(
            service.sync_scope(
                scope_id=scope_id, hinted_hash=pushed, force_fetch=force_fetch, req_time=asked
            )
        )

    first = refresh(ids[0])
    await asyncio.wait_for(fetches.entered.wait(), _WAIT)
    others = [refresh(scope_id) for scope_id in ids[1:]]
    batches = GitPolicyFetcher.pending_branches
    await _until(lambda: batches.get(_source_id(url), {}) == {"master": len(others)})
    fetches.release.set()
    await asyncio.wait_for(asyncio.gather(first, *others), _WAIT)

    assert len(fetches.calls) == 2


@pytest.mark.parametrize("cap", [1000, 0], ids=["narrow", "cap-0"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("origin", "git_http")
async def test_a_down_remote_costs_three_fetches_for_fifty_waiting_refreshes(
    cap: int, tmp_path: Path, url: str, fetches: _Fetches, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A down remote costs three fetches for fifty waiting refreshes.

    The fetch that runs as they arrive, the one that carries them all, and
    one more for all of them once the backoff allows; then the backoff governs.

    (0.9 fetched once per waiting refresh.)
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES", cap)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", 0.5)
    names = tuple(f"w{i}" for i in range(50))
    service = _service(tmp_path, [_scope_on(url, "master")] + [_scope_on(url, n) for n in names])
    await service.sync_scope(scope_id="s-master")
    fetches.refuse_from = 0

    await _behind_a_held_fetch(service, url, fetches, names)

    assert len(fetches.calls) == 3
    assert not _pending(url)


@pytest.mark.asyncio
@pytest.mark.usefixtures("origin")
async def test_a_failed_stand_in_past_the_longest_wait_is_left_to_the_backoff(
    *,
    tmp_path: Path,
    url: str,
    git_http: GitHttpServer,
    fetches: _Fetches,
    monkeypatch: pytest.MonkeyPatch,
    records: list[Record],
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", 60.0)
    monkeypatch.setattr(git_fetcher, "_FAILED_STAND_IN_MAX_WAIT_SECONDS", 30.0)
    service = await _cloned(tmp_path, url, git_http, ("master", "b1", "b2"))
    fetches.refuse = {1}

    await _behind_a_held_fetch(service, url, fetches, ("b1", "b2"))

    assert len(fetches.calls) == 2
    assert [
        r
        for r in records
        if r["message"].startswith("Not fetching") and "backed off" in r["message"]
    ]


@pytest.mark.asyncio
async def test_a_sync_that_names_a_commit_fetches_once_after_its_stand_in_failed(
    tmp_path: Path, url: str, origin: GitOrigin, git_http: GitHttpServer, fetches: _Fetches
) -> None:
    """A forced sync whose commit hint the clone lacks fetches once after its stand-in failed.

    Not for the hint and for the failure each.
    """
    service = await _cloned(tmp_path, url, git_http, ("master", "b1"))
    _push(origin, "b1")
    await _refresh(service, "s-b1")
    asked = _now()
    fetches.refuse = {1}
    await _refresh(service, "s-b1")
    GitPolicyFetcher.source_backoff.clear()

    await service.sync_scope(
        scope_id="s-b1", hinted_hash="0" * 40, force_fetch=True, req_time=asked
    )

    assert len(fetches.calls) == 3


@pytest.mark.asyncio
@pytest.mark.usefixtures("origin")
async def test_a_fetch_that_never_reached_the_remote_records_nothing(
    tmp_path: Path, url: str, git_http: GitHttpServer, fetches: _Fetches
) -> None:
    service = await _cloned(tmp_path, url, git_http, ("master", "b1"))
    marks = _clone_path(tmp_path, url) / ".git" / "opal-fetched"
    before = sorted(p.name for p in marks.iterdir())
    fetches.raise_at[0] = _NOT_REACHED["busy"]

    await _refresh(service, "s-b1")

    assert not GitPolicyFetcher.branch_attempts.get(_source_id(url), {})
    assert sorted(p.name for p in marks.iterdir()) == before


# --- the batch holds only the syncs that wait ------------------------------------


@pytest.mark.asyncio
async def test_a_sync_that_does_not_fetch_leaves_no_branch_in_the_batch(
    tmp_path: Path, url: str, origin: GitOrigin, git_http: GitHttpServer, fetches: _Fetches
) -> None:
    """A sync that does not fetch leaves no branch in the batch.

    An unforced sync of a branch the clone has (a PUT that moves nothing), a
    hinted refresh whose commit is there: the next refresh asks only for its
    own branch.
    """
    origin.branch("b1")
    origin.branch("b2")
    service = await _cloned(tmp_path, url, git_http, ("master", "b1", "b2", "dev"))
    head = _remote_heads(_clone_path(tmp_path, url))["dev"]
    await service.sync_scope(scope_id="s-b2", req_time=_now())
    await service.sync_scope(scope_id="s-dev", hinted_hash=head, req_time=_now())
    assert fetches.calls == []
    assert not _pending(url)

    await _refresh(service, "s-b1")

    assert _listings(git_http) == [["refs/heads/b1"]]


@pytest.mark.asyncio
async def test_a_sync_after_its_scope_was_purged_leaves_no_batch_entry(tmp_path: Path) -> None:
    url = "https://git.example/never.git"

    async def deleted() -> bool:
        return False

    fetcher = GitPolicyFetcher(tmp_path / "base", "s", _source(url, "b"), liveness_probe=deleted)
    GitPolicyFetcher.forget_fetches(_source_id(url))

    await fetcher.fetch_and_notify_on_changes(force_fetch=True, req_time=_now())

    assert not GitPolicyFetcher.pending_branches


def test_syncs_of_one_branch_leave_the_batch_one_by_one(tmp_path: Path) -> None:
    url = "https://git.example/repo.git"
    first = GitPolicyFetcher(tmp_path, "s1", _source(url, "b"))
    second = GitPolicyFetcher(tmp_path, "s2", _source(url, "b"))

    one, two = first._join_batch(), second._join_batch()
    first._leave_batch(one)
    assert _pending(url) == {"b"}
    second._leave_batch(two)
    assert not GitPolicyFetcher.pending_branches

    taken = first._join_batch()
    first._take_batch()
    second._join_batch()
    first._leave_batch(taken)  # its batch was taken: the new one stays
    assert _pending(url) == {"b"}


# --- a sync pass ----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("fetches")
async def test_a_pass_asks_for_every_tracked_branch_in_one_fetch(
    tmp_path: Path, url: str, origin: GitOrigin, git_http: GitHttpServer
) -> None:
    branches = ("master", "dev", "feature/x", "b1")
    service = await _cloned(tmp_path, url, git_http, branches)
    pushed = _push(origin, "b1", "dev", "other")

    await service.sync_scopes(run_due_repacks=False)

    assert _listings(git_http) == [_heads(branches)]
    heads = _remote_heads(_clone_path(tmp_path, url))
    assert heads["b1"] == pushed["b1"]
    assert heads["dev"] == pushed["dev"]
    assert "other" not in heads


@pytest.mark.asyncio
@pytest.mark.usefixtures("origin", "fetches")
async def test_a_poll_only_pass_asks_for_the_branches_of_scopes_it_does_not_poll(
    tmp_path: Path, url: str, git_http: GitHttpServer
) -> None:
    """The pass's branches come from every scope, before the poll-only filter."""
    polled = _scope("s-polled", url, "master")
    polled.policy.poll_updates = True
    service = ScopesService(
        base_dir=tmp_path / "base",
        scopes=cast(ScopeRepository, _Scopes([polled, _scope("s-quiet", url, "quiet")])),
        pubsub_endpoint=cast(PubSubEndpoint, _PubSub()),
    )
    await service.sync_scope(scope_id="s-polled")
    git_http.bodies.clear()

    await service.sync_scopes(only_poll_updates=True, run_due_repacks=False)

    assert _listings(git_http) == [_heads({"master", "quiet"})]


@pytest.mark.asyncio
@pytest.mark.usefixtures("fetches")
async def test_a_pass_over_the_cap_fetches_the_whole_refspec(
    tmp_path: Path,
    url: str,
    origin: GitOrigin,
    git_http: GitHttpServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES", 2)
    service = await _cloned(tmp_path, url, git_http, ("master", "dev", "b1"))
    pushed = _push(origin, "other")
    earlier = _now()
    GitPolicyFetcher.branch_attempts[_source_id(url)] = {"dev": (earlier, False)}

    await service.sync_scopes(run_due_repacks=False)

    assert _listings(git_http) == [["refs/heads/"]]
    clone = _clone_path(tmp_path, url)
    assert _remote_heads(clone)["other"] == pushed["other"]
    started = GitPolicyFetcher.repos_last_fetched[_source_id(url)].timestamp()
    assert _mark(clone, "ALL").stat().st_mtime == pytest.approx(started, abs=0.01)
    # Answered for every branch by the fetch of every branch from now on.
    assert _source_id(url) not in GitPolicyFetcher.branch_attempts


@pytest.mark.asyncio
async def test_a_cap_of_0_makes_a_refresh_fetch_the_whole_refspec(
    *,
    tmp_path: Path,
    url: str,
    origin: GitOrigin,
    git_http: GitHttpServer,
    fetches: _Fetches,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES", 0)
    service = await _cloned(tmp_path, url, git_http, ("master", "b1"))
    pushed = _push(origin, "b1", "other")

    await _refresh(service, "s-b1")

    assert _listings(git_http) == [["refs/heads/"]]
    assert "refspecs" not in fetches.calls[0]
    heads = _remote_heads(_clone_path(tmp_path, url))
    assert heads["other"] == pushed["other"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("origin", "fetches")
async def test_with_a_cap_of_0_a_branch_that_cannot_be_a_ref_still_fetches(
    tmp_path: Path, url: str, git_http: GitHttpServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a cap of 0 every fetch takes the whole refspec, as before 0.10.

    Every fetch takes the whole refspec, as before 0.10, a refresh of a
    scope whose branch no fetch can bring included.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES", 0)
    service = _service(tmp_path, [_scope("s-master", url, "master"), _scope("s-tilde", url, "x~1")])
    await service.sync_scope(scope_id="s-master")
    git_http.bodies.clear()

    await _refresh(service, "s-tilde")

    assert _listings(git_http) == [["refs/heads/"]]


@pytest.mark.asyncio
@pytest.mark.usefixtures("origin", "fetches")
async def test_a_pass_s_fetch_takes_the_waiting_refreshes_branches(
    tmp_path: Path, url: str, git_http: GitHttpServer
) -> None:
    """A refresh waiting for the clone while the pass's fetch is about to start rides it."""
    service = await _cloned(tmp_path, url, git_http, ("master", "b1"))
    GitPolicyFetcher.pending_branches[_source_id(url)] = {"waiting": 1}

    await service.sync_scopes(run_due_repacks=False)

    assert _listings(git_http) == [_heads({"master", "b1", "waiting"})]
    assert not GitPolicyFetcher.pending_branches.get(_source_id(url), {})


# --- the fetch marks --------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("fetches")
async def test_fetch_marks_hold_the_fetch_start(
    tmp_path: Path, url: str, origin: GitOrigin, git_http: GitHttpServer
) -> None:
    service = await _cloned(tmp_path, url, git_http, ("master", "b1"))
    clone = _clone_path(tmp_path, url)
    cloned = GitPolicyFetcher.repos_last_fetched[_source_id(url)].timestamp()
    assert _mark(clone, "ALL").stat().st_mtime == pytest.approx(cloned, abs=0.01)
    _push(origin, "b1")

    await _refresh(service, "s-b1")

    started, succeeded = GitPolicyFetcher.branch_attempts[_source_id(url)]["b1"]
    assert succeeded is True
    assert _branch_mark(clone, "b1").stat().st_mtime == pytest.approx(started.timestamp(), abs=0.01)
    assert not _branch_mark(clone, "master").exists()
    assert not _mark(clone, "FAILED").exists()
    assert GitPolicyFetcher.repos_last_fetched[_source_id(url)].timestamp() == cloned


@pytest.mark.parametrize("cap", [1000, 0], ids=["narrow", "cap-0"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("origin")
async def test_a_fetch_that_fails_at_the_remote_marks_what_it_asked_for(
    *,
    cap: int,
    tmp_path: Path,
    url: str,
    git_http: GitHttpServer,
    fetches: _Fetches,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fetch that fails at the remote marks what it asked for.

    A failed narrow fetch marks each branch it asked for, not the whole
    clone; a failed fetch of every branch writes FAILED.
    """
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES", cap)
    service = await _cloned(tmp_path, url, git_http, ("master", "b1"))
    clone = _clone_path(tmp_path, url)
    fetches.refuse = {0}

    await _refresh(service, "s-b1")

    started, succeeded = GitPolicyFetcher.branch_attempts[_source_id(url)]["b1"]
    assert succeeded is False
    failed = _mark(clone, "FAILED") if cap == 0 else _failed_mark(clone, "b1")
    assert failed.stat().st_mtime == pytest.approx(started.timestamp(), abs=0.01)
    other = _failed_mark(clone, "b1") if cap == 0 else _mark(clone, "FAILED")
    assert not other.exists()
    assert not _branch_mark(clone, "b1").exists()
    assert _source_id(url) in GitPolicyFetcher.source_backoff


def test_a_mark_of_every_branch_takes_the_older_marks_and_dead_temp_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marks = tmp_path / "opal-fetched"
    git_fetcher._write_fetch_marks(marks, ["old", "older.failed", "FAILED"], 100.0)
    git_fetcher._write_fetch_marks(marks, ["newer"], 300.0)
    (marks / ".left.0a1b2c3d").write_text("")
    monkeypatch.setattr(git_fetcher, "_FETCH_MARK_TEMP_SECONDS", 3600.0)

    git_fetcher._write_fetch_marks(marks, ["ALL"], 200.0)

    assert sorted(p.name for p in marks.iterdir()) == [".left.0a1b2c3d", "ALL", "newer"]
    monkeypatch.setattr(git_fetcher, "_FETCH_MARK_TEMP_SECONDS", -1.0)
    git_fetcher._write_fetch_marks(marks, ["ALL"], 200.0)
    assert sorted(p.name for p in marks.iterdir()) == ["ALL", "newer"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("fetches")
async def test_a_marks_write_that_fails_is_one_warning_and_the_fetch_still_counts(
    tmp_path: Path, url: str, origin: GitOrigin, git_http: GitHttpServer, records: list[Record]
) -> None:
    service = await _cloned(tmp_path, url, git_http, ("master", "b1"))
    marks = _clone_path(tmp_path, url) / ".git" / "opal-fetched"
    shutil.rmtree(marks)
    marks.write_text("not a directory")
    pushed = _push(origin, "b1")

    await _refresh(service, "s-b1")
    await _refresh(service, "s-b1")

    warned = [
        r for r in records if r["level"].name == "WARNING" and "Could not record" in r["message"]
    ]
    assert len(warned) == 1
    assert str(marks) in warned[0]["message"]
    assert GitPolicyFetcher.branch_attempts[_source_id(url)]["b1"][1] is True
    assert _remote_heads(_clone_path(tmp_path, url))["b1"] == pushed["b1"]
    assert _source_id(url) not in GitPolicyFetcher.source_backoff


# --- what git is given --------------------------------------------------------------


@pytest.mark.asyncio
async def test_negotiation_tips_are_the_requested_branches_existing_refs(
    tmp_path: Path, url: str, origin: GitOrigin, git_http: GitHttpServer, fetches: _Fetches
) -> None:
    """Git (before 2.4x) refuses a --negotiation-tip that does not resolve."""
    service = await _cloned(tmp_path, url, git_http, ("master", "dev", "nb"))
    _push(origin, "dev", "nb")

    await _refresh(service, "s-dev")
    await _refresh(service, "s-nb")

    assert [c["negotiation_tips"] for c in fetches.calls] == [
        ["refs/remotes/origin/dev"],
        [],
    ]
    assert [c["refspecs"] for c in fetches.calls] == [
        ["+refs/heads/dev*:refs/remotes/origin/dev*"],
        ["+refs/heads/nb*:refs/remotes/origin/nb*"],
    ]


@pytest.mark.asyncio
async def test_cli_fetch_gives_git_the_refspecs_and_tips_it_is_given(
    tmp_path: Path, git_origin: GitOrigin, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone = tmp_path / "clone"
    source = _source(git_origin.url, "master")
    await git_cli.cli_clone(git_origin.url, clone, source, remote="origin", timeout=30)
    master = git_origin.commit("master")
    dev = git_origin.commit("dev")
    seen: list[list[str]] = []
    real = git_cli._run_git

    async def spy(args: list[str], **kwargs: Any) -> None:
        seen.append(list(args))
        return await real(args, **kwargs)

    monkeypatch.setattr(git_cli, "_run_git", spy)

    await cli_fetch(
        clone,
        "origin",
        source,
        prune=False,
        timeout=30,
        refspecs=["+refs/heads/master*:refs/remotes/origin/master*"],
        negotiation_tips=["refs/remotes/origin/master"],
    )

    (args,) = seen
    end = args.index("--")
    assert "--negotiation-tip=refs/remotes/origin/master" in args[:end]
    assert args[end + 2 :] == ["+refs/heads/master*:refs/remotes/origin/master*"]
    heads = _remote_heads(clone)
    assert heads["master"] == master
    assert heads["dev"] != dev


@pytest.mark.asyncio
async def test_cli_fetch_refuses_an_empty_refspec_list(
    tmp_path: Path, git_origin: GitOrigin
) -> None:
    with pytest.raises(ValueError, match="no refspec"):
        await cli_fetch(
            tmp_path,
            "origin",
            _source(git_origin.url, "master"),
            prune=False,
            timeout=30,
            refspecs=[],
        )


# --- the setting, and forgetting a source ---------------------------------------------


def test_a_negative_cap_stops_the_server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES", True)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES", -1)
    with pytest.raises(ValueError, match="SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES=-1"):
        validate_git_cli_settings()


def test_the_cap_defaults_to_1000(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPAL_SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES", raising=False)

    config = OpalServerConfig(prefix="OPAL_")

    assert config.SCOPES_GIT_CLI_NARROW_FETCH_MAX_BRANCHES == 1000


def test_a_purge_and_reset_caches_forget_the_batch_and_the_attempts(tmp_path: Path) -> None:
    now = _now()
    for forget in (
        lambda: purge_local_memory("src-0", str(tmp_path / "src-0")),
        GitPolicyFetcher.reset_caches,
    ):
        GitPolicyFetcher.pending_branches["src-0"] = {"b": 1}
        GitPolicyFetcher.branch_attempts["src-0"] = {"b": (now, False)}

        forget()

        assert "src-0" not in GitPolicyFetcher.pending_branches
        assert "src-0" not in GitPolicyFetcher.branch_attempts


def test_fetched_after_reads_the_branch_s_last_attempt(tmp_path: Path) -> None:
    url = "https://git.example/repo.git"
    fetcher = GitPolicyFetcher(tmp_path, "s", _source(url, "b"))
    t = _now()
    later = t + dt.timedelta(seconds=1)
    earlier = t - dt.timedelta(seconds=1)
    source_id = _source_id(url)

    assert fetcher._fetched_after("b", t) is None
    GitPolicyFetcher.branch_attempts[source_id] = {"b": (later, False)}
    assert fetcher._fetched_after("b", t) is False
    assert fetcher._fetched_after("other", t) is None
    GitPolicyFetcher.branch_attempts[source_id] = {"b": (later, True)}
    assert fetcher._fetched_after("b", t) is True
    GitPolicyFetcher.branch_attempts[source_id] = {"b": (earlier, True)}
    assert fetcher._fetched_after("b", t) is None
    GitPolicyFetcher.branch_attempts[source_id] = {"b": (t, True)}
    assert fetcher._fetched_after("b", t) is None
    GitPolicyFetcher.repos_last_fetched[source_id] = later
    assert fetcher._fetched_after("other", t) is True
    GitPolicyFetcher.repos_last_fetched[source_id] = t
    assert fetcher._fetched_after("other", t) is None


@pytest.mark.asyncio
async def test_force_fetch_not_downgraded_by_sibling_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A fetch of one source does not stand in for a forced refresh of another."""
    fetcher_x = GitPolicyFetcher(
        tmp_path, "scope_x", _source("https://example.com/repo-x.git", "main")
    )
    fetcher_y = GitPolicyFetcher(
        tmp_path, "scope_y", _source("https://example.com/repo-y.git", "main")
    )

    req_time = _now()
    GitPolicyFetcher.repos_last_fetched[fetcher_x._source_id] = req_time + dt.timedelta(seconds=1)

    monkeypatch.setattr(
        "opal_server.git_fetcher.RepoInterface.has_remote_branch",
        lambda _repo, _branch, _remote: True,
    )

    repo = cast(pygit2.Repository, object())
    assert await fetcher_y._should_fetch(repo=repo, force_fetch=True, req_time=req_time) is True
