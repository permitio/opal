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
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Never, TYPE_CHECKING

import pytest
from opal_common.schemas.policy_source import GitPolicyScopeSource, NoAuthData
from opal_common.tests.loop_clock import LoopClock
from opal_server import git_cli
from opal_server import git_fetcher as git_fetcher_module
from opal_server.config import opal_server_config
from opal_server.git_fetcher import GitPolicyFetcher, SourceLookupTimeoutError
from opal_server.scopes import source_url
from opal_server.tests.git_clone import ManualClock, TimeWith

if TYPE_CHECKING:
    from pathlib import Path

_NAME = "repo.example.test"
_ADDRESS = "192.0.2.10"
_RESOLVER_DOWN = "Temporary failure in name resolution"
# A password that holds an encoded @: read whole and decoded, the URL shows
# "Abc123@repo.example.test" where a host would be.
_PASSWORD_URL = f"https://alice:Pa%40Abc123@{_NAME}/org/r.git"


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_ALLOW_LOCAL_ADDRESSES", False)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 3600.0)
    monkeypatch.setattr(git_fetcher_module, "_source_lookups", None)
    yield
    git_fetcher_module._source_lookups = None


class _Resolver:
    """Names resolve to what the test says, once ``gate`` is set, if there is
    one, and ``meanwhile()`` has returned; any other name does not resolve, or,
    with ``unanswered``, gets no answer (EAI_AGAIN).
    """

    def __init__(self) -> None:
        self.answers = {_NAME: [_ADDRESS]}
        self.asked = []
        self.threads = []
        self.gate = None
        self.meanwhile = lambda: None
        self.unanswered = False

    def getaddrinfo(self, host, port, *args: Any, **kwargs: Any):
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
def resolver(monkeypatch: pytest.MonkeyPatch):
    fake = _Resolver()
    monkeypatch.setattr(source_url.socket, "getaddrinfo", fake.getaddrinfo)
    yield fake
    if fake.gate is not None:
        fake.gate.set()


class _GitStopped(git_cli.GitCliError):
    """What the stand-in for git raises, once it has seen how it was run."""


@pytest.fixture
def git_runs(monkeypatch: pytest.MonkeyPatch):
    """Git as the command line would run it, stopped before it starts: the
    timeout and the http.curloptResolve each run was given.
    """
    runs = []

    async def _run_git(args, *, env, timeout, redact, op, on_started=None) -> Never:
        count = int(env.get("GIT_CONFIG_COUNT", "0"))
        pins = [
            env[f"GIT_CONFIG_VALUE_{i}"]
            for i in range(count)
            if env[f"GIT_CONFIG_KEY_{i}"] == "http.curloptResolve"
        ]
        runs.append({"timeout": timeout, "pins": pins})
        await op.not_started()
        raise _GitStopped(128, "fatal: stopped by the test")

    async def _no_redirect(url, remote, resolved, limit, **kwargs: Any) -> None:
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


def _fetcher(tmp_path: Path, url=f"https://{_NAME}/org/r.git"):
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
    url, pin, resolver, git_runs, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(git_cli, "_git_pins", lambda: True)

    with pytest.raises(_GitStopped):
        await _fetcher(tmp_path, url)._clone_measured()

    assert resolver.asked == [_NAME]
    assert git_runs[0]["pins"] == [pin]


@pytest.mark.asyncio
async def test_only_the_host_the_op_connects_to_is_looked_up(
    resolver, git_runs, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not a piece of the password: a resolver that gets no answer for one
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
    resolver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One ERROR, counted as local, that names the source's URL redacted and the resolver's error."""
    from opal_common.monitoring import metrics
    from opal_common.tests.log_capture import capture_records

    counted = []
    monkeypatch.setattr(
        metrics,
        "increment",
        lambda metric, value=1, tags=None: counted.append((metric, tags)),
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
    resolver, git_runs, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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
async def test_the_lookup_does_not_wait_for_the_default_executor(resolver, tmp_path: Path) -> None:
    """The loop's default executor, which builds policy bundles, is busy: the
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
    resolver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 0.3)
    resolver.gate = threading.Event()  # never set: the lookup never ends

    with pytest.raises(SourceLookupTimeoutError) as failed:
        async with asyncio.timeout(30):
            await _fetcher(tmp_path)._clone_measured()

    assert isinstance(failed.value, TimeoutError)
    message = str(failed.value)
    assert "SCOPES_GIT_FETCH_TIMEOUT" in message
    assert "0.3" in message
    assert "resolv" in message
    assert "nothing was fetched" in message


@pytest.mark.asyncio
async def test_a_hung_lookup_fails_the_sync_as_a_timeout(
    resolver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sync of a scope whose lookup hangs: counted and logged as a
    timeout, naming the lookup, and backed off as one.
    """
    from opal_common.monitoring import metrics
    from opal_common.tests.log_capture import capture_records

    counted = []
    monkeypatch.setattr(
        metrics,
        "increment",
        lambda metric, value=1, tags=None: counted.append((metric, tags)),
    )
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 0.3)
    resolver.gate = threading.Event()
    fetcher = _fetcher(tmp_path)

    with capture_records() as logs:
        async with asyncio.timeout(30):
            await fetcher.fetch_and_notify_on_changes()

    assert (
        "opal_server.scopes.git_op_failures",
        {"op": "clone", "reason": "timeout"},
    ) in counted
    errors = [r["message"] for r in logs.emitted if r["level"].name == "ERROR"]
    assert any("SourceLookupTimeoutError" in e for e in errors), errors
    assert fetcher._backoff_entry() is not None


@pytest.mark.asyncio
async def test_lookups_queued_behind_hung_ones_fail_at_their_timeout_too(
    resolver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_MAX_WORKERS", 1)
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 0.3)
    resolver.gate = threading.Event()
    hung = asyncio.ensure_future(_fetcher(tmp_path / "a")._check_source_allowed())
    await _asked(resolver)

    queued = _fetcher(tmp_path / "b", f"https://{_NAME}/org/other.git")
    with pytest.raises(SourceLookupTimeoutError):
        async with asyncio.timeout(30):
            await queued._check_source_allowed()

    assert resolver.asked == [_NAME], "the second lookup was not queued"
    with pytest.raises(SourceLookupTimeoutError):
        await hung
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", 3600.0)
    resolver.gate.set()
    async with asyncio.timeout(30):
        await _fetcher(tmp_path / "c")._check_source_allowed()


@pytest.mark.asyncio
async def test_git_gets_what_the_lookup_left_of_the_timeout(
    resolver, git_runs, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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


@pytest.mark.parametrize("timeout", [0.0, -1.0, float("inf")])
@pytest.mark.asyncio
async def test_with_no_timeout_the_lookup_is_not_bounded(
    timeout, resolver, git_runs, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opal_server_config, "SCOPES_GIT_FETCH_TIMEOUT", timeout)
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

    assert git_runs[0]["timeout"] == timeout


@pytest.mark.asyncio
async def test_a_name_that_resolves_to_a_local_address_is_still_refused(
    resolver, tmp_path: Path
) -> None:
    resolver.answers[_NAME] = ["127.0.0.1"]

    with pytest.raises(source_url.ScopeSourceRefusedError):
        await _fetcher(tmp_path)._check_source_allowed()


@pytest.mark.asyncio
async def test_a_forked_worker_gets_lookup_threads_of_its_own(
    resolver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lookup threads of the master a worker was forked from are not the
    worker's: after the fork handler, lookups run on threads it starts.

    The handler runs here on stand-ins for the globals it resets that
    belong to the whole session.
    """
    import weakref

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
