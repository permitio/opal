"""The lookup of a scope source's host name before each clone and fetch.

Each op resolves the name once: the git command line is given the
addresses the check found (http.curloptResolve) instead of a second
lookup. The lookup runs on threads of its own, not on the event loop's
default executor, which builds policy bundles, and counts inside
SCOPES_GIT_FETCH_TIMEOUT: a lookup that hangs fails the op at the timeout,
with an error that names the lookup, and git gets what is left.
"""

import asyncio
import socket
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Never, TypedDict

import pytest
from opal_common.monitoring import metrics
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.tests.log_capture import capture_records
from opal_common.tests.loop_clock import LoopClock, loop_turns
from opal_server import git_cli
from opal_server import git_fetcher as git_fetcher_module
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher, SourceLookupTimeoutError
from opal_server.scopes import source_url
from opal_server.tests.git_clone import ManualClock, TimeWith

_NAME = "repo.example.test"
_ADDRESS = "192.0.2.10"
_RESOLVER_DOWN = "Temporary failure in name resolution"
# A password that holds an encoded @: read whole and decoded, the URL shows
# "Abc123@repo.example.test" where a host would be.
_PASSWORD_URL = f"https://alice:Pa%40Abc123@{_NAME}/org/r.git"


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 3600.0)
    monkeypatch.setattr(git_fetcher_module, "_source_lookups", None)
    yield
    git_fetcher_module._source_lookups = None


class _Resolver:
    """Names resolve to what the test says; any other name does not resolve.

    They resolve once ``gate`` is set, if there is one, and ``meanwhile()``
    has returned; any other name does not resolve, or, with ``unanswered``,
    gets no answer (EAI_AGAIN).
    """

    def __init__(self) -> None:
        self.answers: dict[str, list[str]] = {_NAME: [_ADDRESS]}
        self.asked: list[str] = []
        self.threads: list[threading.Thread] = []
        self.gate: threading.Event | None = None
        self.meanwhile: Callable[[], None] = lambda: None
        self.unanswered = False

    def getaddrinfo(
        self, host: str, port: int | None, *_args: Any, **_kwargs: Any
    ) -> list[tuple[socket.AddressFamily, socket.SocketKind, int, str, tuple[str, int]]]:
        self.asked.append(host)
        self.threads.append(threading.current_thread())
        if self.gate is not None:
            self.gate.wait()
        self.meanwhile()
        if host not in self.answers and self.unanswered:
            raise socket.gaierror(socket.EAI_AGAIN, _RESOLVER_DOWN)
        if host not in self.answers:
            raise socket.gaierror(socket.EAI_NONAME, "unknown name")
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port or 0))
            for address in self.answers[host]
        ]


@pytest.fixture
def resolver(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Resolver]:
    fake = _Resolver()
    monkeypatch.setattr(source_url.socket, "getaddrinfo", fake.getaddrinfo)
    yield fake
    if fake.gate is not None:
        fake.gate.set()


class _GitStopped(git_cli.GitCliError):
    """What the stand-in for git raises, once it has seen how it was run."""


class _GitRun(TypedDict):
    """How the stand-in for git was run: its timeout and its http.curloptResolve pins."""

    timeout: float
    pins: list[str]


@pytest.fixture
def git_runs(monkeypatch: pytest.MonkeyPatch) -> list[_GitRun]:
    """Git as the command line would run it, stopped before it starts.

    Gives the timeout and the http.curloptResolve each run was given.
    """
    runs: list[_GitRun] = []

    async def _run_git(
        _args: list[str], *, env: dict[str, str], op: git_cli._Op, **kwargs: Any
    ) -> Never:
        count = int(env.get("GIT_CONFIG_COUNT", "0"))
        pins = [
            env[f"GIT_CONFIG_VALUE_{i}"]
            for i in range(count)
            if env[f"GIT_CONFIG_KEY_{i}"] == "http.curloptResolve"
        ]
        runs.append({"timeout": kwargs["timeout"], "pins": pins})
        await op.not_started()
        raise _GitStopped(128, "fatal: stopped by the test")

    async def _no_redirect(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(git_cli, "_run_git", _run_git)
    # git stands in for itself: OPAL's request for the source's redirects
    # asks nothing of the network either (see git_source_redirect_test).
    monkeypatch.setattr(git_cli, "_redirect_of", _no_redirect)
    return runs


async def _asked(resolver: _Resolver) -> None:
    """Wait until a lookup is under way on its thread."""
    deadline = time.monotonic() + 30
    while not resolver.asked:
        assert time.monotonic() < deadline, "nothing was looked up"
        await asyncio.sleep(0.01)


def _fetcher(tmp_path: Path, url: str = f"https://{_NAME}/org/r.git") -> GitPolicyFetcher:
    source = GitPolicyScopeSource(
        source_type="git", url=url, branch="main", auth=NoAuthData(auth_type="none")
    )
    return GitPolicyFetcher(tmp_path, "scope-a", source)


@pytest.mark.parametrize(
    ("url", "pin"),
    [
        (f"https://{_NAME}/org/r.git", f"{_NAME}:443:{_ADDRESS}"),
        ("http://Repo.Example.Test.:8080/org/r.git", f"{_NAME}.:8080:{_ADDRESS}"),
    ],
)
@pytest.mark.asyncio
async def test_a_git_command_line_clone_resolves_the_name_once(
    *,
    url: str,
    pin: str,
    resolver: _Resolver,
    git_runs: list[_GitRun],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(git_cli, "_git_pins", lambda: True)

    with pytest.raises(_GitStopped):
        await _fetcher(tmp_path, url)._clone_measured()

    assert resolver.asked == [_NAME]
    assert git_runs[0]["pins"] == [pin]


@pytest.mark.asyncio
async def test_only_the_host_the_op_connects_to_is_looked_up(
    resolver: _Resolver, git_runs: list[_GitRun], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the host the op connects to is looked up, not a piece of the password.

    A resolver that gets no answer for one
    fails nothing, and git is given the host's addresses.
    """
    monkeypatch.setattr(git_cli, "_git_pins", lambda: True)
    resolver.unanswered = True

    with pytest.raises(_GitStopped):
        await _fetcher(tmp_path, _PASSWORD_URL)._clone_measured()

    assert resolver.asked == [_NAME]
    assert git_runs[0]["pins"] == [f"{_NAME}:443:{_ADDRESS}"]


@pytest.mark.asyncio
async def test_a_lookup_the_resolver_did_not_answer_logs_no_piece_of_the_password(
    resolver: _Resolver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One ERROR, counted as local, that names the source's URL redacted.

    It names the resolver's error too.
    """
    counted: list[tuple[str, dict[str, str] | None]] = []
    monkeypatch.setattr(
        metrics,
        "increment",
        lambda metric, tags=None: counted.append((metric, tags)),
    )
    resolver.answers = {}
    resolver.unanswered = True

    with capture_records() as logs:
        await _fetcher(tmp_path, _PASSWORD_URL).fetch_and_notify_on_changes()

    assert (
        "opal_server.scopes.git_op_failures",
        {"op": "clone", "reason": "local"},
    ) in counted
    (error,) = [r["message"] for r in logs.deployed if r["level"].name == "ERROR"]
    assert _RESOLVER_DOWN in error
    assert f"***@{_NAME}" in error
    assert "abc123" not in error.lower()
    assert resolver.asked == [_NAME]


@pytest.mark.asyncio
async def test_a_name_that_does_not_resolve_is_looked_up_once_and_not_fetched(
    resolver: _Resolver, git_runs: list[_GitRun], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git would resolve it again, unchecked: refused before git runs."""
    monkeypatch.setattr(git_cli, "_git_pins", lambda: True)
    url = "https://nowhere.example.test/org/r.git"

    with pytest.raises(git_cli.GitCliRefusedSourceError, match="does not resolve"):
        await _fetcher(tmp_path, url)._clone_measured()

    assert resolver.asked == ["nowhere.example.test"]
    assert git_runs == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("git_runs")
async def test_the_lookup_does_not_wait_for_the_default_executor(
    resolver: _Resolver, tmp_path: Path
) -> None:
    """The source's lookup does not queue behind the loop's busy default executor.

    The loop's default executor, which builds policy bundles, is busy: the
    source's lookup does not queue behind it.
    """
    loop = asyncio.get_running_loop()
    busy = ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(busy)
    release = threading.Event()
    blocked = loop.run_in_executor(None, release.wait)
    try:
        async with asyncio.timeout(30):  # the executor stays busy until the end
            await _fetcher(tmp_path)._check_source_allowed()
        assert resolver.asked == [_NAME]
        assert not any(thread.name.startswith("ThreadPoolExecutor") for thread in resolver.threads)
    finally:
        release.set()
        await blocked


@pytest.mark.asyncio
async def test_a_lookup_that_hangs_fails_the_op_at_the_timeout(
    resolver: _Resolver, tmp_path: Path
) -> None:
    resolver.gate = threading.Event()  # never set: the lookup never ends
    clock = LoopClock()

    cloning = asyncio.ensure_future(_fetcher(tmp_path)._clone_measured())
    await _asked(resolver)
    clock.advance(opal_server_config.SCOPES_GIT_FETCH_TIMEOUT)
    with pytest.raises(SourceLookupTimeoutError) as failed:
        async with asyncio.timeout(30):
            await cloning

    assert isinstance(failed.value, TimeoutError)
    message = str(failed.value)
    assert "SCOPES_GIT_FETCH_TIMEOUT" in message
    assert f"({opal_server_config.SCOPES_GIT_FETCH_TIMEOUT}s)" in message
    assert "resolv" in message
    assert "nothing was fetched" in message


@pytest.mark.asyncio
async def test_a_hung_lookup_fails_the_sync_as_a_timeout(
    resolver: _Resolver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sync of a scope whose lookup hangs fails as a timeout.

    It is counted and logged as a
    timeout, naming the lookup, and backed off as one.
    """
    counted: list[tuple[str, dict[str, str] | None]] = []
    monkeypatch.setattr(
        metrics,
        "increment",
        lambda metric, tags=None: counted.append((metric, tags)),
    )
    # the backoff an hour long, so that it cannot run out before the test looks at it
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_BACKOFF_BASE_SECONDS", 3600.0)
    resolver.gate = threading.Event()
    fetcher = _fetcher(tmp_path)
    clock = LoopClock()

    with capture_records() as logs:
        syncing = asyncio.ensure_future(fetcher.fetch_and_notify_on_changes())
        await _asked(resolver)
        clock.advance(opal_server_config.SCOPES_GIT_FETCH_TIMEOUT)
        async with asyncio.timeout(30):
            await syncing

    assert (
        "opal_server.scopes.git_op_failures",
        {"op": "clone", "reason": "timeout"},
    ) in counted
    errors = [r["message"] for r in logs.emitted if r["level"].name == "ERROR"]
    assert any("SourceLookupTimeoutError" in e for e in errors), errors
    assert fetcher._backoff_entry() is not None


@pytest.mark.asyncio
async def test_lookups_queued_behind_hung_ones_fail_at_their_timeout_too(
    resolver: _Resolver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 1)
    resolver.gate = threading.Event()
    clock = LoopClock()
    hung = asyncio.ensure_future(_fetcher(tmp_path / "a")._check_source_allowed())
    await _asked(resolver)

    other = _fetcher(tmp_path / "b", f"https://{_NAME}/org/other.git")
    queued = asyncio.ensure_future(other._check_source_allowed())
    await loop_turns()  # the queued lookup starts its wait for its timeout
    clock.advance(opal_server_config.SCOPES_GIT_FETCH_TIMEOUT)
    with pytest.raises(SourceLookupTimeoutError):
        async with asyncio.timeout(30):
            await queued

    assert resolver.asked == [_NAME], "the second lookup was not queued"
    with pytest.raises(SourceLookupTimeoutError):
        await hung
    resolver.gate.set()
    async with asyncio.timeout(30):
        await _fetcher(tmp_path / "c")._check_source_allowed()


@pytest.mark.asyncio
async def test_git_gets_what_the_lookup_left_of_the_timeout(
    resolver: _Resolver, git_runs: list[_GitRun], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clone's timeout is SCOPES_GIT_CLONE_TIMEOUT, here the fetch's."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", 3600.0)
    clock = ManualClock()
    monkeypatch.setattr(git_fetcher_module, "time", TimeWith(clock))

    def _ten_minutes_pass() -> None:
        clock.now += 600

    resolver.meanwhile = _ten_minutes_pass

    with pytest.raises(_GitStopped):
        await _fetcher(tmp_path)._clone_measured()

    assert 0 < git_runs[0]["timeout"] <= 3000


@pytest.mark.parametrize(("fetch_timeout", "left"), [(3600.0, 40.0), (30.0, 10.0), (0.0, 40.0)])
@pytest.mark.asyncio
async def test_a_list_of_branches_has_a_limit_of_its_own_that_the_lookup_counts_in(
    *,
    fetch_timeout: float,
    left: float,
    resolver: _Resolver,
    git_runs: list[_GitRun],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Of 60 seconds, or a shorter fetch timeout, a lookup of 20 leaves git the rest."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", fetch_timeout)
    clock = ManualClock()
    monkeypatch.setattr(git_fetcher_module, "time", TimeWith(clock))

    def _twenty_seconds_pass() -> None:
        clock.now += 20

    resolver.meanwhile = _twenty_seconds_pass

    with pytest.raises(_GitStopped):
        await _fetcher(tmp_path).list_remote_branches(1)

    assert 0 < git_runs[0]["timeout"] <= left


@pytest.mark.asyncio
async def test_a_list_of_branches_whose_lookup_hangs_fails_at_its_limit(
    resolver: _Resolver, git_runs: list[_GitRun], tmp_path: Path
) -> None:
    """Not after the hour a fetch has here."""
    resolver.gate = threading.Event()  # never set: the lookup never ends
    clock = LoopClock()

    listing = asyncio.ensure_future(_fetcher(tmp_path).list_remote_branches(1))
    await _asked(resolver)
    clock.advance(60)
    with pytest.raises(SourceLookupTimeoutError, match=r"\(60\.0s\)"):
        async with asyncio.timeout(30):
            await listing

    assert git_runs == []


@pytest.mark.asyncio
async def test_a_list_of_branches_whose_lookup_gets_no_answer_fails_as_a_lookup(
    resolver: _Resolver, git_runs: list[_GitRun], tmp_path: Path
) -> None:
    """The remote check takes it for a host that does not answer, and no other local failure."""
    resolver.answers, resolver.unanswered = {}, True

    with pytest.raises(git_cli.GitCliLookupError, match=_RESOLVER_DOWN):
        await _fetcher(tmp_path).list_remote_branches(1)

    assert git_runs == []


@pytest.mark.asyncio
async def test_git_does_not_start_when_the_check_left_nothing_of_the_timeout(
    resolver: _Resolver, git_runs: list[_GitRun], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git reads a timeout of 0 or less as no limit, so the clone must not be given one."""
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 600.0)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_CLONE_TIMEOUT", 600.0)
    clock = ManualClock()
    monkeypatch.setattr(git_fetcher_module, "time", TimeWith(clock))
    fetcher = _fetcher(tmp_path)
    check = fetcher._check_source_allowed

    async def ten_minutes_check() -> object:
        checked = await check()
        clock.now += 600
        return checked

    monkeypatch.setattr(fetcher, "_check_source_allowed", ten_minutes_check)

    with pytest.raises(git_fetcher_module.SourceLookupTimeoutError, match="SCOPES_GIT_CLONE"):
        await fetcher._clone_measured()

    assert resolver.asked == [_NAME]
    assert git_runs == []


@pytest.mark.parametrize("fetch_timeout", [0.0, -1.0, float("inf")])
@pytest.mark.asyncio
async def test_with_no_timeout_the_lookup_is_not_bounded(
    *,
    fetch_timeout: float,
    resolver: _Resolver,
    git_runs: list[_GitRun],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", fetch_timeout)
    resolver.gate = threading.Event()
    clock = LoopClock()

    cloning = asyncio.ensure_future(_fetcher(tmp_path)._clone_measured())
    await _asked(resolver)
    clock.advance(10**6)
    await asyncio.sleep(0.01)  # a timer that ran out by now runs before this one
    assert not cloning.done()
    resolver.gate.set()
    with pytest.raises(_GitStopped):
        async with asyncio.timeout(30):
            await cloning

    assert git_runs[0]["timeout"] == fetch_timeout


@pytest.mark.asyncio
async def test_a_name_that_resolves_to_a_local_address_is_still_refused(
    resolver: _Resolver, tmp_path: Path
) -> None:
    resolver.answers[_NAME] = ["127.0.0.1"]

    with pytest.raises(source_url.ScopeSourceRefusedError):
        await _fetcher(tmp_path)._check_source_allowed()


@pytest.mark.asyncio
async def test_a_forked_worker_gets_lookup_threads_of_its_own(
    resolver: _Resolver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A forked worker's lookups run on threads it starts, not on the master's.

    The lookup threads of the master a worker was forked from are not the
    worker's: after the fork handler, lookups run on threads it starts.

    The handler runs here on stand-ins for the globals it resets that
    belong to the whole session.
    """
    await _fetcher(tmp_path)._check_source_allowed()
    master_threads = set(resolver.threads)
    for name, value in (
        ("_git_busy_lock", threading.Lock()),
        ("_live_ops_semaphores", weakref.WeakKeyDictionary()),
        ("_git_busy", set()),
        ("_repack_lock_fds", set()),
        ("_repack_lock", threading.Lock()),
    ):
        monkeypatch.setattr(git_fetcher_module, name, value)

    git_fetcher_module._reset_git_executor_after_fork()
    await _fetcher(tmp_path)._check_source_allowed()

    assert resolver.asked == [_NAME, _NAME]
    assert resolver.threads[1] not in master_threads
